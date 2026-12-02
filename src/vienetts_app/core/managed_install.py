"""Shared managed-install primitives (Phase 2 Task 1).

The VieNeu model installer and the managed CUDA runtime grew the same
low-level machinery independently: size/SHA-256 verification, Windows path
handling, free-space preflight, staging → active promotion with rollback,
retry-bounded removal, HTTPS-only download policy and HTTP range validation.
This module owns those primitives once so the Qwen runtime/model managers can
reuse them instead of copying them a third time.

Nothing here imports Qt, torch, or huggingface_hub.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import stat
import sys
import threading
import time
import uuid
import zipfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request

from vienetts_app.core.paths import to_extended

CHUNK_SIZE = 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 30

# Hosts a managed download may come from. Both are immutable artifact hosts
# used by the pinned manifests; anything else is rejected at manifest time.
ALLOWED_DOWNLOAD_HOSTS = frozenset({"download.pytorch.org", "files.pythonhosted.org"})

# Windows: a locked target makes os.replace/rmtree fail with ERROR_SHARING_
# VIOLATION or ERROR_ACCESS_DENIED. Retry briefly instead of failing the task.
# Antivirus and OneDrive placeholders can hold a file for over a second, so
# the budget runs ~3s rather than a sub-second window.
REMOVAL_ATTEMPTS = 10
REMOVAL_RETRY_SECONDS = 0.3

# Windows: antivirus/indexer/Explorer can briefly lock a file or directory
# during atomic rename; ride out PermissionError before failing.
REPLACE_LOCK_ATTEMPTS = 5
REPLACE_LOCK_DELAY_S = 0.2


class InstallPromotionError(RuntimeError):
    """Promotion of a staging directory failed; the previous install is intact."""


def tree_size_bytes(roots: Iterable[Path]) -> int:
    """Total size of regular files under ``roots``; missing roots count 0.

    ``hf_hub_download`` streams partial content into ``*.incomplete`` files
    under the local staging tree, so a download's real progress is measurable
    off the disk while the blocking call owns the calling thread. Files that
    vanish mid-scan (a completed ``.incomplete`` being renamed away) are
    skipped rather than failing the sample.
    """
    total = 0
    for root in roots:
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            try:
                if path.is_file() and not path.is_symlink():
                    total += path.stat().st_size
            except OSError:
                continue
    return total


@contextmanager
def sampled_progress(
    measure: Callable[[], int],
    report: Callable[[int], None],
    *,
    interval_seconds: float = 0.25,
) -> Iterator[None]:
    """Report ``measure()`` deltas on a timer while a blocking call runs.

    Downloaders without a byte callback (``hf_hub_download``) own the calling
    thread for a whole file, so byte-level progress has to come from watching
    the staging tree itself: ``measure`` reads the bytes on disk and ``report``
    publishes the value whenever it changes. The sampler is a daemon thread and
    always stops when the block exits — success, error, or cancellation.
    """
    stop = threading.Event()
    last = -1

    def _sample() -> None:
        nonlocal last
        while not stop.wait(interval_seconds):
            try:
                value = measure()
            except Exception:  # noqa: BLE001 - a stat race must not kill sampling
                continue
            if value != last:
                last = value
                report(value)

    thread = threading.Thread(target=_sample, name="install-progress-sampler", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1.0)


def sha256_of(path: Path) -> str:
    """Streaming SHA-256 of ``path`` (never loads the file into memory).

    The argument is used as given: re-wrapping it with ``Path(...)`` would pick
    the platform flavour from ``os.name`` at call time and break tests (and
    Windows-path fakes) that patch ``os.name``.
    """
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK_SIZE), b""):
            digest.update(block)
    return digest.hexdigest()


def file_matches(
    path: Path,
    size_bytes: int,
    sha256: str,
    *,
    known_sha256: str | None = None,
) -> bool:
    """True when ``path`` exists with exactly ``size_bytes`` and ``sha256``.

    Missing files, wrong sizes, unreadable files and digest mismatches all
    report False — the caller treats every case as "download it again".
    When ``known_sha256`` was computed inline while streaming from offset 0,
    the file's size is still checked via ``stat`` without reading it back.
    """
    try:
        if not path.is_file():
            return False
        if path.stat().st_size != size_bytes:
            return False
    except OSError:
        return False
    if known_sha256 is not None:
        return known_sha256 == sha256
    try:
        return sha256_of(path) == sha256
    except OSError:
        return False


# (size, mtime_ns, inode) of a file at the moment it last hashed clean.
FileStamp = tuple[int, int, int]


def file_stamp(path: Path) -> FileStamp | None:
    """Cheap identity of ``path``'s current bytes: ``(size, mtime_ns, inode)``.

    None when the file cannot be stat'ed. One ``stat`` call, no read.
    """
    try:
        info = path.stat()
    except OSError:
        return None
    return (int(info.st_size), int(info.st_mtime_ns), int(info.st_ino))


def _coerce_stamp(value: object) -> FileStamp | None:
    """A persisted stamp (tuple, or a list after JSON) — anything else is None."""
    if not isinstance(value, tuple | list) or len(value) != 3:
        return None
    if not all(isinstance(part, int) and not isinstance(part, bool) for part in value):
        return None
    return (value[0], value[1], value[2])


def _stamps_equal(stored: FileStamp, current: FileStamp) -> bool:
    if stored[:2] != current[:2]:
        return False
    # Some Windows filesystems report st_ino 0: size + mtime decide alone.
    return stored[2] == 0 or current[2] == 0 or stored[2] == current[2]


def file_matches_stamped(
    path: Path, size_bytes: int, sha256: str, stamp: object = None
) -> FileStamp | None:
    """``file_matches`` with a stat fast path; returns the stamp to persist.

    A ``stamp`` recorded when ``path`` last hashed clean, and still equal to
    the file's current stamp, trusts that verification without reading a
    byte. A missing, malformed or different stamp falls back to the full
    size + SHA-256 check. Returns the file's current stamp on a match (fresh
    after a hash), None on any mismatch — the caller re-downloads, exactly as
    with ``file_matches``.
    """
    stored = _coerce_stamp(stamp)
    if stored is not None and stored[0] == size_bytes:
        current = file_stamp(path)
        if current is None:
            return None
        if _stamps_equal(stored, current):
            return current
    if not file_matches(path, size_bytes, sha256):
        return None
    return file_stamp(path)


#: install.json key holding ``{record key: [size, mtime_ns, inode]}``.
STAMPS_KEY = "stamps"
VERIFY_MODES = ("stamp", "full")


def require_verify_mode(mode: str) -> str:
    """``mode`` when it names a verification mode; ValueError otherwise."""
    if mode not in VERIFY_MODES:
        raise ValueError(f"unknown verification mode: {mode!r}")
    return mode


def split_install_record(metadata: object) -> tuple[object, dict[str, object]]:
    """``(record without stamps, recorded stamps)`` from a parsed install.json.

    The manifest comparison runs on the record alone: stamps are a cache of
    the last clean hash, never part of what the install claims to be.
    """
    if not isinstance(metadata, dict):
        return metadata, {}
    record = dict(metadata)
    stamps = record.pop(STAMPS_KEY, None)
    return record, dict(stamps) if isinstance(stamps, dict) else {}


class StampLedger:
    """Verifies an install's files against its recorded stamps, one by one.

    ``mode="stamp"`` trusts an unchanged stamp (one ``stat``); ``"full"``
    hashes every file regardless. Every file that verifies contributes its
    current stamp to ``fresh``, which :meth:`persist` writes back when it
    differs from what was recorded — a legacy record hashes once, then never
    again until a file changes.
    """

    def __init__(self, recorded: Mapping[str, object], *, mode: str = "stamp") -> None:
        self._recorded = dict(recorded)
        self._full = require_verify_mode(mode) == "full"
        self.fresh: dict[str, FileStamp] = {}

    def matches(self, key: str, path: Path, size_bytes: int, sha256: str) -> bool:
        stamp = file_matches_stamped(
            path, size_bytes, sha256, None if self._full else self._recorded.get(key)
        )
        if stamp is None:
            return False
        self.fresh[key] = stamp
        return True

    def record(self, key: str, path: Path) -> FileStamp | None:
        """Record the current stat stamp of a file that was just verified."""
        stamp = file_stamp(path)
        if stamp is not None:
            self.fresh[key] = stamp
        return stamp

    def as_dict(self) -> dict[str, list[int]]:
        """JSON-ready mapping of freshly recorded stamps."""
        return {key: list(stamp) for key, stamp in sorted(self.fresh.items())}

    def with_stamps(self, record: Mapping[str, object]) -> dict[str, object]:
        """Copy ``record`` with freshly verified stamps attached for ``install.json``."""
        return {**record, STAMPS_KEY: self.as_dict()}

    def persist(self, install_path: Path, record: object) -> None:
        """Rewrite ``install_path`` with the fresh stamps (best effort, atomic)."""
        stamps = self.as_dict()
        if stamps == self._recorded or not isinstance(record, dict):
            return
        payload = json.dumps({**record, STAMPS_KEY: stamps}, sort_keys=True)
        temporary = install_path.with_name(f".{install_path.name}.{uuid.uuid4().hex}.tmp")
        writable_temp = _writable_path(temporary)
        try:
            writable_temp.write_text(payload, encoding="utf-8")
            replace_retrying(temporary, install_path)
        except OSError:
            # A read-only or locked tree still verifies — it just hashes again.
            with contextlib.suppress(OSError):
                writable_temp.unlink(missing_ok=True)
            return
        self._recorded = stamps


def normalize_windows_path(value: str) -> str:
    """Strip the extended-length prefix so two Windows spellings compare equal."""
    value = value.replace("/", "\\")
    if value.startswith("\\\\?\\UNC\\"):
        return "\\\\" + value[8:]
    if value.startswith("\\\\?\\"):
        return value[4:]
    return value


def is_same_file(first: Path, second: Path) -> bool:
    """True when both paths denote the same file, including Windows spellings."""
    if first == second:
        return True
    s1 = str(first)
    s2 = str(second)
    if (
        os.name == "nt"
        or "\\" in s1
        or "\\" in s2
        or s1.startswith("\\\\?\\")
        or s2.startswith("\\\\?\\")
    ) and normalize_windows_path(s1).lower() == normalize_windows_path(s2).lower():
        return True
    with contextlib.suppress(OSError):
        if first.resolve() == second.resolve():
            return True
    with contextlib.suppress(OSError):
        if first.is_file() and second.is_file() and os.path.samefile(first, second):
            return True
    return False


def free_space_bytes(
    path: Path,
    disk_usage: Callable[[Path], object] = shutil.disk_usage,
) -> int | None:
    """Free bytes on the volume holding ``path``; None when unmeasurable."""
    try:
        usage = disk_usage(path)
        return int(usage.free)  # type: ignore[attr-defined]
    except (OSError, TypeError, ValueError, AttributeError):
        return None


def replace_retrying(
    source: Path,
    target: Path,
    *,
    attempts: int | None = None,
    delay_s: float | None = None,
) -> None:
    """``os.replace`` riding out brief Windows locks (antivirus/OneDrive)."""
    max_attempts = max(1, REPLACE_LOCK_ATTEMPTS if attempts is None else attempts)
    sleep_s = REPLACE_LOCK_DELAY_S if delay_s is None else delay_s
    src = _writable_path(source)
    dst = _writable_path(target)
    for attempt in range(max_attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt + 1 >= max_attempts:
                raise
            time.sleep(sleep_s)


def _normalize_containment_path(raw: str) -> str:
    if os.name == "nt" or raw.startswith("\\\\?\\"):
        raw = normalize_windows_path(raw)
    return os.path.normcase(os.path.abspath(raw))


def _path_within_root(candidate: str, root: Path) -> bool:
    try:
        cand_norm = _normalize_containment_path(candidate)
        root_norm = _normalize_containment_path(os.fspath(root))
        return os.path.commonpath([cand_norm, root_norm]) == root_norm
    except ValueError:
        return False


def _make_readonly_handler(
    root: Path,
) -> Callable[[Callable[..., object], str | Path, BaseException], None]:
    def _onexc(
        func: Callable[..., object],
        failed_path: str | Path,
        exc: BaseException,
    ) -> None:
        if not isinstance(exc, PermissionError):
            raise exc
        if not os.path.islink(failed_path):
            with contextlib.suppress(OSError):
                current = os.stat(failed_path).st_mode
                if stat.S_ISDIR(current):
                    os.chmod(failed_path, current | stat.S_IRWXU)
                else:
                    os.chmod(failed_path, current | stat.S_IWRITE | stat.S_IREAD)
        parent = os.path.dirname(os.fspath(failed_path))
        if parent and _path_within_root(parent, root) and not os.path.islink(parent):
            with contextlib.suppress(OSError):
                parent_mode = os.stat(parent).st_mode
                if not (parent_mode & stat.S_IWUSR):
                    os.chmod(parent, parent_mode | stat.S_IRWXU)
        func(failed_path)

    return _onexc


def _rmtree_error_kwargs(root: Path) -> dict[str, object]:
    onexc = _make_readonly_handler(root)
    if sys.version_info >= (3, 12):
        return {"onexc": onexc}

    def _onerror(
        func: Callable[..., object],
        failed_path: str | Path,
        exc_info: tuple[type[BaseException], BaseException, object],
    ) -> None:
        onexc(func, failed_path, exc_info[1])

    return {"onerror": _onerror}


def safe_remove(path: Path, *, strict: bool = False) -> None:
    """Remove a file, symlink or directory tree, retrying briefly on Windows.

    Routes ``path`` through :func:`_writable_path` so Windows trees past
    ``MAX_PATH`` can be deleted, and clears read-only attributes inside the
    target tree via ``shutil.rmtree``'s error handler.

    When ``strict`` is False (default), a locked target is retried
    (``REMOVAL_ATTEMPTS``) before giving up silently (best-effort cleanup).
    When ``strict`` is True, any failure — or a target that still exists after
    the retry budget — raises ``OSError``.
    """
    target = _writable_path(path)
    last_error: OSError | None = None
    rmtree_kwargs = _rmtree_error_kwargs(target)
    for attempt in range(REMOVAL_ATTEMPTS):
        try:
            if target.is_symlink() or target.is_file():
                try:
                    target.unlink(missing_ok=True)
                except PermissionError:
                    if not target.is_symlink():
                        with contextlib.suppress(OSError):
                            mode = os.stat(target).st_mode
                            os.chmod(target, mode | stat.S_IWRITE | stat.S_IREAD)
                    target.unlink(missing_ok=True)
            elif target.exists():
                shutil.rmtree(target, **rmtree_kwargs)
            if not (target.is_symlink() or target.exists()):
                return
            last_error = OSError(f"path still exists after removal: {path}")
        except OSError as exc:
            last_error = exc
        if attempt + 1 == REMOVAL_ATTEMPTS:
            if strict:
                raise (last_error or OSError(f"could not remove path: {path}"))
            return
        time.sleep(REMOVAL_RETRY_SECONDS)


@contextmanager
def promoted_install(
    staging: Path,
    active: Path,
    previous: Path,
    *,
    active_usable: Callable[[], bool] = lambda: True,
) -> Iterator[None]:
    """Atomically swap ``staging`` into ``active``, restoring on any failure.

    ``active`` is first moved aside to ``previous`` when it exists and
    ``active_usable()`` reports it is worth keeping; an unusable active install
    is discarded. The body runs with the new install in place: raise
    :class:`InstallPromotionError` (or anything else) to roll back, or return
    normally to drop the previous install.
    """
    try:
        safe_remove(previous, strict=True)
    except OSError as exc:
        raise InstallPromotionError(f"promotion failed: {exc}") from exc
    had_previous = False
    if active.exists():
        if active_usable():
            try:
                replace_retrying(active, previous)
            except OSError as exc:
                raise InstallPromotionError(f"promotion failed: {exc}") from exc
            had_previous = True
        else:
            try:
                safe_remove(active, strict=True)
            except OSError as exc:
                raise InstallPromotionError(f"promotion failed: {exc}") from exc
    try:
        replace_retrying(staging, active)
    except OSError as exc:
        if had_previous and not active.exists() and previous.exists():
            with contextlib.suppress(OSError):
                replace_retrying(previous, active)
        raise InstallPromotionError(f"promotion failed: {exc}") from exc
    try:
        yield
    except BaseException:
        safe_remove(active)
        if had_previous:
            with contextlib.suppress(OSError):
                replace_retrying(previous, active)
        raise
    if had_previous:
        safe_remove(previous)


def check_download_url(
    url: str,
    *,
    allowed_hosts: frozenset[str] = ALLOWED_DOWNLOAD_HOSTS,
    required_path_prefixes: tuple[str, ...] = (),
    filename: str | None = None,
) -> None:
    """Reject anything that is not a direct HTTPS artifact from an allowed host.

    Used at manifest build time: a wrong host, a non-HTTPS scheme, query or
    fragment parameters, a path that is not the wheel itself, or a missing
    path prefix all raise with the offending URL in the message.
    """
    parsed = urlsplit(url)
    if parsed.scheme != "https":
        raise ValueError(f"download URL must use HTTPS: {url}")
    if parsed.hostname not in allowed_hosts:
        raise ValueError(f"download URL host is unsupported: {url}")
    if parsed.query or parsed.fragment:
        raise ValueError(f"download URL must be a direct artifact: {url}")
    if filename is not None:
        if Path(unquote(parsed.path)).name != filename:
            raise ValueError(f"download URL must point at {filename}: {url}")
    elif not unquote(parsed.path).rsplit("/", 1)[-1]:
        raise ValueError(f"download URL must be a direct artifact: {url}")
    if required_path_prefixes and not parsed.path.startswith(required_path_prefixes):
        raise ValueError(f"download URL must be a pinned artifact: {url}")


class NoRedirectHandler(HTTPRedirectHandler):
    """Turn redirects into HTTP errors rather than following a new URL."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def response_status(response: object) -> int:
    """HTTP status of a response-like object (0 when unknown)."""
    status = getattr(response, "status", None)
    if isinstance(status, int):
        return status
    getcode = getattr(response, "getcode", None)
    if callable(getcode):
        return int(getcode())
    return 0


def response_url(response: object) -> str | None:
    """Final URL of a response-like object (None when unknown)."""
    geturl = getattr(response, "geturl", None)
    if callable(geturl):
        value = geturl()
        return str(value) if value is not None else None
    value = getattr(response, "url", None)
    return str(value) if value is not None else None


def response_header(response: object, name: str) -> str | None:
    """Header value from a response-like object (None when absent)."""
    headers = getattr(response, "headers", None)
    getter = getattr(headers, "get", None)
    value = getter(name) if callable(getter) else None
    return str(value) if value is not None else None


def range_is_honored(response: object, *, offset: int, size_bytes: int, expected_url: str) -> bool:
    """True only for a correct ``206`` response resuming at ``offset``.

    A server that ignores ``Range`` (200), reports a different total size, or
    answers from a redirected URL is not resumed against — the caller restarts
    the download instead of appending to a possibly different artifact.
    """
    if response_url(response) != expected_url:
        return False
    content_range = response_header(response, "Content-Range")
    if response_status(response) != 206 or content_range is None:
        return False
    try:
        unit, values = content_range.split(" ", 1)
        byte_range, total = values.split("/", 1)
        start, end = (int(value) for value in byte_range.split("-", 1))
    except ValueError:
        return False
    return unit.lower() == "bytes" and start == offset and end >= start and total == str(size_bytes)


def stream_to_file(
    response: object,
    target: Path,
    *,
    mode: str,
    cancelled: Callable[[], bool],
    maximum_bytes: int,
    on_bytes: Callable[[int], None] | None = None,
) -> str | None:
    """Copy a response body to ``target`` in bounded chunks.

    Raises :class:`DownloadCancelled` when ``cancelled()`` flips mid-stream and
    ``OSError`` when the body would exceed the manifest size (a lying server
    must not fill the disk). Partial bytes stay on disk so a retry resumes.

    When streaming fresh from offset 0 (``mode="wb"`` or ``mode="ab"`` onto a
    missing/empty file), computes and returns the SHA-256 hex digest inline so
    callers can skip a redundant full-file hash pass. Returns ``None`` when
    appending onto existing bytes.
    """
    reader = getattr(response, "read", None)
    if not callable(reader):
        raise OSError("download response is not readable")
    writable = _writable_path(target)
    current_bytes = writable.stat().st_size if mode == "ab" and writable.exists() else 0
    digest = hashlib.sha256() if current_bytes == 0 else None
    with writable.open(mode) as destination:
        while True:
            if cancelled():
                raise DownloadCancelled
            chunk = reader(CHUNK_SIZE)
            if not chunk:
                return digest.hexdigest() if digest is not None else None
            if len(chunk) > maximum_bytes - current_bytes:
                raise OSError("download response exceeds declared artifact size")
            destination.write(chunk)
            if digest is not None:
                digest.update(chunk)
            current_bytes += len(chunk)
            if on_bytes is not None:
                on_bytes(current_bytes)
            if cancelled():
                raise DownloadCancelled


class DownloadCancelled(Exception):
    """Control flow for a cancelled streaming download."""


def is_safe_archive_member(name: str, mode: int) -> bool:
    """Reject absolute paths, drive letters, traversal, and symlink members."""
    cleaned = name.replace("\\", "/")
    if not cleaned or cleaned.startswith("/") or (len(cleaned) > 1 and cleaned[1] == ":"):
        return False
    parts = [part for part in cleaned.split("/") if part]
    if any(part == ".." for part in parts):
        return False
    return not stat.S_ISLNK(mode)


@dataclass(frozen=True)
class RuntimeWheel:
    """One pinned wheel artifact: what to download and how to verify it."""

    filename: str
    url: str
    size_bytes: int
    sha256: str


def _writable_path(destination: Path) -> Path:
    """``\\\\?\\``-prefixed spelling of ``destination`` on Windows.

    Managed trees live under ``%LOCALAPPDATA%`` and wheels carry deep member
    paths (``torch/include/...``); a long user name pushes real paths past
    the legacy 260-char MAX_PATH. Writes go through ``to_extended`` so they
    work without depending on ``LongPathsEnabled`` or a manifest flag.
    """
    if os.name != "nt":
        return destination
    extended = to_extended(destination)
    if str(extended).startswith("\\\\?\\"):
        return extended
    return destination


def wheel_member_destination(root: Path, member: zipfile.ZipInfo) -> tuple[Path, bool]:
    """Map a wheel member to a path inside ``root`` or reject it as unsafe."""
    name = member.filename.replace("\\", "/")
    if not is_safe_archive_member(name, member.external_attr >> 16):
        raise ValueError(f"unsafe wheel member: {member.filename}")
    destination = (root / Path(*PurePosixPath(name).parts)).resolve()
    if not destination.is_relative_to(root.resolve()):
        raise ValueError(f"unsafe wheel member: {member.filename}")
    return destination, member.is_dir()


def validate_wheel_layout(
    archive: zipfile.ZipFile,
    root: Path,
    claimed_outputs: dict[Path, bool],
) -> tuple[list[tuple[zipfile.ZipInfo, Path]], dict[Path, bool]]:
    """Validate every member before any of them is written to disk.

    Two wheels in one runtime must not silently overwrite each other: a file
    that is already claimed, or that would be replaced by a directory (or the
    other way round), rejects the whole archive.

    A claimed file also claims every directory above it (``pkg/mod.py`` claims
    ``pkg``), so "something is already claimed below this path" is a dict hit
    rather than a walk of every claimed path. That walk was quadratic in the
    closure: the pinned Qwen runtime is ~30k members, so ~430M path comparisons
    — hours of CPU, and the install never reached ``ready`` (2026-09-21).
    """
    outputs = dict(claimed_outputs)
    validated: list[tuple[zipfile.ZipInfo, Path]] = []
    for member in archive.infolist():
        destination, is_directory = wheel_member_destination(root, member)
        existing = outputs.get(destination)
        if existing is not None and (not existing or not is_directory):
            raise ValueError(f"unsafe wheel member: {member.filename}")
        for parent in destination.parents:
            if parent == root.parent:
                break
            if outputs.get(parent) is False:
                raise ValueError(f"unsafe wheel member: {member.filename}")
        outputs[destination] = is_directory or existing is True
        if not is_directory:
            # Implied directories: the ancestors of a claimed file cannot later
            # be claimed as a file themselves, which is exactly what the
            # previous "is any claimed file inside this path" scan rejected.
            for parent in destination.parents:
                if parent == root.parent or parent in outputs:
                    break
                outputs[parent] = True
        validated.append((member, destination))
    return validated, outputs


def extract_wheel_archive(
    filename: str,
    archive_path: Path,
    site_packages: Path,
    claimed_outputs: dict[Path, bool],
) -> None:
    """Expand a verified wheel into ``site_packages`` without unsafe writes.

    A rejected archive is deleted: it must never be reused for a retry.
    """
    try:
        with zipfile.ZipFile(archive_path) as archive:
            validated, validated_outputs = validate_wheel_layout(
                archive,
                site_packages,
                claimed_outputs,
            )
            for member, destination in validated:
                writable = _writable_path(destination)
                if member.is_dir():
                    writable.mkdir(parents=True, exist_ok=True)
                    continue
                writable.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, writable.open("wb") as output:
                    shutil.copyfileobj(source, output, CHUNK_SIZE)
            claimed_outputs.clear()
            claimed_outputs.update(validated_outputs)
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        archive_path.unlink(missing_ok=True)
        raise OSError(str(exc)) from exc


def download_wheel_archive(
    wheel: RuntimeWheel,
    target: Path,
    *,
    cancelled: Callable[[], bool],
    opener: Callable[..., object],
    downloader: Callable[[RuntimeWheel, Path], None] | None = None,
    timeout: float = DOWNLOAD_TIMEOUT_SECONDS,
    on_bytes: Callable[[int], None] | None = None,
) -> str | None:
    """Download one pinned artifact, resuming a partial ``target`` when safe.

    ``downloader`` replaces the HTTP path (tests, offline mirrors). Otherwise a
    ``Range`` request resumes, and any response that is not a verified ``206``
    for the manifest URL restarts the download from zero — an ignored range or
    a redirect must never be appended to.

    Returns the inline SHA-256 hex digest when the whole file was streamed from
    offset 0, or ``None`` when resumed or fetched via a custom ``downloader``.
    """
    writable = _writable_path(target)
    writable.parent.mkdir(parents=True, exist_ok=True)
    if downloader is not None:
        downloader(wheel, target)
        return None

    try:
        offset = writable.stat().st_size
    except OSError:
        offset = 0
    if offset >= wheel.size_bytes:
        writable.unlink(missing_ok=True)
        offset = 0

    headers = {"Range": f"bytes={offset}-"} if offset else {}
    with opener(Request(wheel.url, headers=headers), timeout=timeout) as response:
        if response_url(response) != wheel.url:
            raise OSError("download response redirected away from the manifest URL")
        if offset and range_is_honored(
            response,
            offset=offset,
            size_bytes=wheel.size_bytes,
            expected_url=wheel.url,
        ):
            return stream_to_file(
                response,
                target,
                mode="ab",
                cancelled=cancelled,
                maximum_bytes=wheel.size_bytes,
                on_bytes=on_bytes,
            )
        if response_status(response) == 200:
            return stream_to_file(
                response,
                target,
                mode="wb",
                cancelled=cancelled,
                maximum_bytes=wheel.size_bytes,
                on_bytes=on_bytes,
            )
    # A malformed 206 response cannot safely be treated as a full download.
    with opener(Request(wheel.url), timeout=timeout) as response:
        if response_url(response) != wheel.url or response_status(response) != 200:
            raise OSError("server did not honor a safe full-download restart")
        return stream_to_file(
            response,
            target,
            mode="wb",
            cancelled=cancelled,
            maximum_bytes=wheel.size_bytes,
            on_bytes=on_bytes,
        )
