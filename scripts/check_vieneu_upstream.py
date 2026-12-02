#!/usr/bin/env python3
"""Check upstream VieNeu-TTS Python SDK and Hugging Face model revisions.

Compares local pins in:
  - ``pyproject.toml`` (``vieneu==...``)
  - ``src/vienetts_app/core/official_model_manifest.py`` (v3-Turbo + MOSS codec)
  - ``src/vienetts_app/core/engine_profiles.py`` (v3-Nano)

against live upstream sources (PyPI, Hugging Face Hub, and best-effort GitHub
compare commits on ``pnnbao97/VieNeu-TTS``). Pure Python stdlib so GitHub
Actions can run it in seconds without installing project dependencies.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

PYPI_PACKAGE = "vieneu"
PYPI_URL = f"https://pypi.org/pypi/{PYPI_PACKAGE}/json"
UPSTREAM_GITHUB_REPO = "pnnbao97/VieNeu-TTS"
ISSUE_LABEL = "upstream-update"
ISSUE_TITLE_PREFIX = "VieNeu upstream update available"
STATE_MARKER_RE = re.compile(r"<!--\s*vieneu-upstream-state:\s*([^\s>]+)\s*-->")
_USER_AGENT = "VieNeuTTSApp-UpstreamCheck/1.0"
_HTTP_TIMEOUT_S = 20
_HTTP_RETRIES = 2

JsonFetcher = Callable[[str, Mapping[str, str] | None], Any]


@dataclass(frozen=True)
class LocalPins:
    """Upstream versions and revisions currently pinned in this repository."""

    sdk_version: str
    turbo_repo: str
    turbo_revision: str
    turbo_onnx_int8_hashes: dict[str, str]
    codec_repo: str
    codec_revision: str
    nano_repo: str
    nano_revision: str


@dataclass(frozen=True)
class ComponentCheck:
    """Comparison result for one tracked upstream component."""

    key: str
    label: str
    pinned: str
    upstream: str
    updated: bool
    url: str
    last_modified: str = ""
    note: str = ""


@dataclass(frozen=True)
class UpstreamReport:
    """Full comparison report across PyPI SDK and Hugging Face model repos."""

    components: tuple[ComponentCheck, ...]
    new_sdk_releases: tuple[str, ...] = ()
    github_compare_url: str = ""
    github_commits: tuple[str, ...] = ()
    turbo_onnx_int8_changed: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def has_updates(self) -> bool:
        return any(item.updated for item in self.components)

    @property
    def state_marker(self) -> str:
        """Deterministic compact fingerprint embedded in the tracking issue."""
        parts = [f"{item.key}={_short_ref(item.upstream)}" for item in self.components]
        return "|".join(parts)

    def component(self, key: str) -> ComponentCheck:
        for item in self.components:
            if item.key == key:
                return item
        raise KeyError(key)

    def to_dict(self) -> dict[str, Any]:
        return {
            "has_updates": self.has_updates,
            "state_marker": self.state_marker,
            "components": [
                {
                    "key": c.key,
                    "label": c.label,
                    "pinned": c.pinned,
                    "upstream": c.upstream,
                    "updated": c.updated,
                    "url": c.url,
                    "last_modified": c.last_modified,
                    "note": c.note,
                }
                for c in self.components
            ],
            "new_sdk_releases": list(self.new_sdk_releases),
            "github_compare_url": self.github_compare_url,
            "github_commits": list(self.github_commits),
            "turbo_onnx_int8_changed": list(self.turbo_onnx_int8_changed),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class IssuePlan:
    """What to do with GitHub Issues for a given report and open-issue list."""

    action: Literal["none", "create", "update", "noop"]
    issue_number: int | None = None
    title: str = ""
    body: str = ""
    comment: str = ""
    reason: str = ""
    changed_summary: tuple[str, ...] = field(default_factory=tuple)


# ── local pin parsing (pure file reads, zero heavy imports) ─────────────────


def _parse_version_key(version: str) -> tuple[int, ...]:
    nums = [int(part) for part in re.findall(r"\d+", version)]
    return tuple(nums) if nums else (0,)


def _short_ref(value: str) -> str:
    if re.fullmatch(r"[0-9a-f]{40}", value):
        return value[:12]
    return value


def _extract_pyproject_vieneu_version(pyproject_path: Path) -> str:
    text = pyproject_path.read_text(encoding="utf-8")
    deps: list[str] = []
    if tomllib is not None:
        data = tomllib.loads(text)
        raw_deps = data.get("project", {}).get("dependencies", [])
        if isinstance(raw_deps, list):
            deps = [str(d) for d in raw_deps]
    else:  # pragma: no cover - Python 3.10 fallback
        deps = re.findall(r'"(vieneu[^"]*)"', text)
    for dep in deps:
        match = re.match(r"^\s*vieneu\s*==\s*([0-9A-Za-z._+-]+)", dep)
        if match:
            return match.group(1)
    raise ValueError(f"Could not find pinned 'vieneu==...' dependency in {pyproject_path}")


def _extract_manifest_pins(manifest_path: Path) -> tuple[str, str, str, str, dict[str, str]]:
    text = manifest_path.read_text(encoding="utf-8")

    def _field(name: str) -> str:
        match = re.search(rf'{name}\s*=\s*"([^"]+)"', text)
        if not match:
            raise ValueError(f"Could not find {name} in {manifest_path}")
        return match.group(1)

    backbone_repo = _field("backbone_repo")
    backbone_revision = _field("backbone_revision")
    codec_repo = _field("codec_repo")
    codec_revision = _field("codec_revision")
    onnx_hashes: dict[str, str] = {}
    for match in re.finditer(
        r'ModelFile\(\s*"backbone"\s*,\s*"(onnx_int8/[^"]+)"\s*,\s*\d+\s*,\s*"([0-9a-f]{64})"\s*,?\s*\)',
        text,
    ):
        onnx_hashes[match.group(1)] = match.group(2)
    return backbone_repo, backbone_revision, codec_repo, codec_revision, onnx_hashes


def _extract_nano_pins(profiles_path: Path) -> tuple[str, str]:
    text = profiles_path.read_text(encoding="utf-8")
    rev_match = re.search(r'VIENEU_NANO_REVISION\s*=\s*"([0-9a-f]{40})"', text)
    if not rev_match:
        raise ValueError(f"Could not find VIENEU_NANO_REVISION in {profiles_path}")
    repo_match = re.search(r'model_repo\s*=\s*"([^"]*VieNeu-TTS-v3-Nano[^"]*)"', text)
    nano_repo = repo_match.group(1) if repo_match else "pnnbao-ump/VieNeu-TTS-v3-Nano"
    return nano_repo, rev_match.group(1)


def read_local_pins(repo_root: Path) -> LocalPins:
    """Read pinned SDK version and HF model revisions from ``repo_root``."""
    sdk_version = _extract_pyproject_vieneu_version(repo_root / "pyproject.toml")
    (
        turbo_repo,
        turbo_rev,
        codec_repo,
        codec_rev,
        turbo_hashes,
    ) = _extract_manifest_pins(repo_root / "src/vienetts_app/core/official_model_manifest.py")
    nano_repo, nano_rev = _extract_nano_pins(repo_root / "src/vienetts_app/core/engine_profiles.py")
    return LocalPins(
        sdk_version=sdk_version,
        turbo_repo=turbo_repo,
        turbo_revision=turbo_rev,
        turbo_onnx_int8_hashes=turbo_hashes,
        codec_repo=codec_repo,
        codec_revision=codec_rev,
        nano_repo=nano_repo,
        nano_revision=nano_rev,
    )


# ── upstream HTTP queries ───────────────────────────────────────────────────


def fetch_json(url: str, headers: Mapping[str, str] | None = None) -> Any:
    """Fetch JSON over HTTPS with bounded retries and timeout."""
    if not url.startswith("https://"):
        raise ValueError(f"Refusing non-HTTPS URL: {url}")
    req_headers = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    last_exc: Exception | None = None
    for attempt in range(_HTTP_RETRIES + 1):
        req = urllib.request.Request(url, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_S) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code < 500 or attempt == _HTTP_RETRIES:
                raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt == _HTTP_RETRIES:
                raise
        time.sleep(1.0 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def _github_headers() -> dict[str, str]:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _newer_pypi_releases(releases: Mapping[str, Any], pinned: str) -> tuple[str, ...]:
    pinned_key = _parse_version_key(pinned)
    newer: list[tuple[tuple[int, ...], str]] = []
    for ver, files in releases.items():
        if not files:
            continue
        # Skip pre-releases / non-numeric noise when comparing cleanly.
        if not re.fullmatch(r"\d+(?:\.\d+)+", ver):
            continue
        key = _parse_version_key(ver)
        if key > pinned_key:
            newer.append((key, ver))
    newer.sort(key=lambda item: item[0])
    return tuple(ver for _, ver in newer)


def _check_turbo_onnx_int8_drift(
    turbo_repo: str,
    upstream_sha: str,
    pinned_hashes: Mapping[str, str],
    fetcher: JsonFetcher,
) -> tuple[str, ...]:
    """Return ``onnx_int8/*`` binary paths whose LFS SHA-256 differs from pinned."""
    url = f"https://huggingface.co/api/models/{turbo_repo}/tree/{upstream_sha}/onnx_int8"
    tree = fetcher(url, None)
    if not isinstance(tree, list):
        return ()
    changed: list[str] = []
    for item in tree:
        if not isinstance(item, dict) or item.get("type") != "file":
            continue
        path = str(item.get("path") or "")
        pinned_sha = pinned_hashes.get(path)
        if not pinned_sha:
            continue
        lfs = item.get("lfs")
        if isinstance(lfs, dict) and isinstance(lfs.get("oid"), str) and lfs["oid"] != pinned_sha:
            changed.append(path)
    return tuple(sorted(changed))


def check_upstream(
    pins: LocalPins,
    *,
    fetcher: JsonFetcher = fetch_json,
) -> UpstreamReport:
    """Query PyPI, Hugging Face, and GitHub compare and build a report."""
    warnings: list[str] = []

    # 1. PyPI `vieneu` SDK
    pypi = fetcher(PYPI_URL, None)
    latest_sdk = str(pypi["info"]["version"])
    releases = pypi.get("releases") or {}
    latest_files = releases.get(latest_sdk) or []
    latest_upload = str(latest_files[0].get("upload_time_iso_8601", "")) if latest_files else ""
    sdk_updated = _parse_version_key(latest_sdk) > _parse_version_key(pins.sdk_version)
    new_releases = _newer_pypi_releases(releases, pins.sdk_version) if sdk_updated else ()

    github_compare_url = ""
    github_commits: list[str] = []
    if sdk_updated:
        github_compare_url = (
            f"https://github.com/{UPSTREAM_GITHUB_REPO}/compare/v{pins.sdk_version}...v{latest_sdk}"
        )
        compare_api = (
            f"https://api.github.com/repos/{UPSTREAM_GITHUB_REPO}/compare/"
            f"v{pins.sdk_version}...v{latest_sdk}"
        )
        try:
            cmp_data = fetcher(compare_api, _github_headers())
            for commit in (cmp_data.get("commits") or [])[-15:]:
                sha = str(commit.get("sha") or "")[:8]
                msg = str((commit.get("commit") or {}).get("message") or "").splitlines()[0]
                if sha and msg:
                    github_commits.append(f"`{sha}` {msg}")
        except Exception as exc:  # noqa: BLE001 - compare summary is best-effort
            warnings.append(f"GitHub compare summary unavailable: {exc}")

    sdk_check = ComponentCheck(
        key="vieneu",
        label="VieNeu Python SDK (`vieneu` on PyPI)",
        pinned=pins.sdk_version,
        upstream=latest_sdk,
        updated=sdk_updated,
        url=f"https://pypi.org/project/{PYPI_PACKAGE}/{latest_sdk}/",
        last_modified=latest_upload[:10],
        note=(f"{len(new_releases)} release(s) ahead" if sdk_updated and new_releases else ""),
    )

    # 2. Hugging Face v3-Turbo
    turbo_meta = fetcher(f"https://huggingface.co/api/models/{pins.turbo_repo}", None)
    turbo_sha = str(turbo_meta["sha"])
    turbo_mod = str(turbo_meta.get("lastModified") or "")[:10]
    turbo_updated = turbo_sha != pins.turbo_revision
    turbo_onnx_changed: tuple[str, ...] = ()
    turbo_note = ""
    if turbo_updated:
        try:
            turbo_onnx_changed = _check_turbo_onnx_int8_drift(
                pins.turbo_repo, turbo_sha, pins.turbo_onnx_int8_hashes, fetcher
            )
            if turbo_onnx_changed:
                turbo_note = f"`onnx_int8` weights changed ({len(turbo_onnx_changed)} file(s))"
            else:
                turbo_note = "repo moved; pinned `onnx_int8` binaries unchanged"
        except Exception as exc:  # noqa: BLE001 - best-effort detail
            warnings.append(f"Could not inspect v3-Turbo onnx_int8 tree: {exc}")

    turbo_check = ComponentCheck(
        key="turbo",
        label=f"HF `{pins.turbo_repo}`",
        pinned=pins.turbo_revision,
        upstream=turbo_sha,
        updated=turbo_updated,
        url=f"https://huggingface.co/{pins.turbo_repo}/commits/main",
        last_modified=turbo_mod,
        note=turbo_note,
    )

    # 3. Hugging Face v3-Nano
    nano_meta = fetcher(f"https://huggingface.co/api/models/{pins.nano_repo}", None)
    nano_sha = str(nano_meta["sha"])
    nano_mod = str(nano_meta.get("lastModified") or "")[:10]
    nano_check = ComponentCheck(
        key="nano",
        label=f"HF `{pins.nano_repo}`",
        pinned=pins.nano_revision,
        upstream=nano_sha,
        updated=nano_sha != pins.nano_revision,
        url=f"https://huggingface.co/{pins.nano_repo}/commits/main",
        last_modified=nano_mod,
    )

    # 4. Hugging Face MOSS Audio Codec ONNX
    codec_meta = fetcher(f"https://huggingface.co/api/models/{pins.codec_repo}", None)
    codec_sha = str(codec_meta["sha"])
    codec_mod = str(codec_meta.get("lastModified") or "")[:10]
    codec_check = ComponentCheck(
        key="codec",
        label=f"HF `{pins.codec_repo}`",
        pinned=pins.codec_revision,
        upstream=codec_sha,
        updated=codec_sha != pins.codec_revision,
        url=f"https://huggingface.co/{pins.codec_repo}/commits/main",
        last_modified=codec_mod,
    )

    return UpstreamReport(
        components=(sdk_check, turbo_check, nano_check, codec_check),
        new_sdk_releases=new_releases,
        github_compare_url=github_compare_url,
        github_commits=tuple(github_commits),
        turbo_onnx_int8_changed=turbo_onnx_changed,
        warnings=tuple(warnings),
    )


# ── markdown rendering & single-issue de-duplication ────────────────────────


def build_issue_title(report: UpstreamReport) -> str:
    changed = [c for c in report.components if c.updated]
    if not changed:
        return ISSUE_TITLE_PREFIX
    highlights: list[str] = []
    for item in changed:
        if item.key == "vieneu":
            highlights.append(f"vieneu {item.upstream}")
        else:
            highlights.append(f"{item.key} {_short_ref(item.upstream)}")
    return f"{ISSUE_TITLE_PREFIX}: {', '.join(highlights)}"


def render_markdown(report: UpstreamReport) -> str:
    lines: list[str] = [
        f"<!-- vieneu-upstream-state: {report.state_marker} -->",
        "",
        "Automated weekly check detected upstream updates for VieNeu-TTS.",
        "",
        "| Component | Pinned | Upstream | Updated | Status |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    for item in report.components:
        status = "⬆️ Update available" if item.updated else "✅ Up to date"
        if item.note:
            status = f"{status} ({item.note})"
        up_link = f"[`{_short_ref(item.upstream)}`]({item.url})"
        mod = item.last_modified or "—"
        lines.append(
            f"| {item.label} | `{_short_ref(item.pinned)}` | {up_link} | {mod} | {status} |"
        )

    if report.new_sdk_releases:
        rels = ", ".join(f"`{v}`" for v in report.new_sdk_releases)
        lines.extend(["", f"**New PyPI releases:** {rels}"])

    if report.github_compare_url:
        lines.extend(["", f"**Upstream diff:** {report.github_compare_url}"])

    if report.github_commits:
        lines.extend(["", "**Recent upstream commits (up to 15):**"])
        for entry in report.github_commits:
            lines.append(f"- {entry}")

    if report.turbo_onnx_int8_changed:
        lines.extend(["", "**Changed `onnx_int8` files on v3-Turbo:**"])
        for path in report.turbo_onnx_int8_changed:
            lines.append(f"- `{path}`")

    lines.extend(
        [
            "",
            "### Update Checklist",
            "- [ ] Review upstream release notes & breaking changes in "
            f"[{UPSTREAM_GITHUB_REPO}](https://github.com/{UPSTREAM_GITHUB_REPO})",
            "- [ ] Bump `vieneu==...` in `pyproject.toml` and run `uv sync --extra dev`",
            "- [ ] If `onnx_int8` weights changed, refresh `official_model_manifest.py` "
            "(bump `OFFICIAL_MODEL_FORMAT` if hashes changed) and re-run `scripts/fetch_models.py`",
            "- [ ] If v3-Nano moved, update `VIENEU_NANO_REVISION` in `engine_profiles.py`",
            "- [ ] Run `ruff check src/ tests/`, `pytest`, and `scripts/update_i18n.sh` "
            "if UI copy changed",
        ]
    )

    if report.warnings:
        lines.extend(["", "<details><summary>Check warnings</summary>", ""])
        for warn in report.warnings:
            lines.append(f"- {warn}")
        lines.append("</details>")

    return "\n".join(lines) + "\n"


def render_step_summary(report: UpstreamReport, plan: IssuePlan | None = None) -> str:
    lines = [
        "## VieNeu Upstream Update Check",
        "",
        "| Component | Pinned | Upstream | Updated | Status |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    for item in report.components:
        status = "⬆️ Update available" if item.updated else "✅ Up to date"
        if item.note:
            status = f"{status} ({item.note})"
        up_link = f"[`{_short_ref(item.upstream)}`]({item.url})"
        mod = item.last_modified or "—"
        lines.append(
            f"| {item.label} | `{_short_ref(item.pinned)}` | {up_link} | {mod} | {status} |"
        )
    if plan is not None:
        lines.extend(["", f"**Issue action:** `{plan.action}` — {plan.reason}"])
    return "\n".join(lines) + "\n"


def _parse_marker(body: str) -> dict[str, str]:
    match = STATE_MARKER_RE.search(body or "")
    if not match:
        return {}
    parsed: dict[str, str] = {}
    for part in match.group(1).split("|"):
        if "=" in part:
            k, v = part.split("=", 1)
            parsed[k.strip()] = v.strip()
    return parsed


def decide_issue_action(
    open_issues: Sequence[Mapping[str, Any]], report: UpstreamReport
) -> IssuePlan:
    """Decide whether to create, update+comment, or no-op the tracking issue."""
    if not report.has_updates:
        return IssuePlan(action="none", reason="All pinned VieNeu components are up to date.")

    title = build_issue_title(report)
    body = render_markdown(report)

    if not open_issues:
        return IssuePlan(
            action="create",
            title=title,
            body=body,
            reason=f"Opening tracking issue for {report.state_marker}.",
        )

    existing = open_issues[0]
    number = int(existing["number"])
    existing_body = str(existing.get("body") or "")
    prev_match = STATE_MARKER_RE.search(existing_body)
    prev_marker = prev_match.group(1) if prev_match else ""
    if prev_marker == report.state_marker:
        return IssuePlan(
            action="noop",
            issue_number=number,
            reason=f"Open issue #{number} already tracks {report.state_marker}.",
        )

    prev_map = _parse_marker(existing_body)
    deltas: list[str] = []
    for item in report.components:
        cur = _short_ref(item.upstream)
        old = prev_map.get(item.key)
        if old and old != cur:
            deltas.append(f"- **{item.label}**: `{old}` → [`{cur}`]({item.url})")
        elif not old and item.updated:
            deltas.append(
                f"- **{item.label}**: `{_short_ref(item.pinned)}` → [`{cur}`]({item.url})"
            )
    if not deltas:
        deltas.append(f"- New upstream state: `{report.state_marker}`")

    comment = (
        "Newer upstream VieNeu changes were detected while this tracking issue is open "
        "(the issue description above has been updated):\n\n" + "\n".join(deltas) + "\n"
    )
    return IssuePlan(
        action="update",
        issue_number=number,
        title=title,
        body=body,
        comment=comment,
        reason=f"Updating open issue #{number} to {report.state_marker}.",
        changed_summary=tuple(deltas),
    )


# ── GitHub CLI issue sync ───────────────────────────────────────────────────


def _run_gh(args: Sequence[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gh", *args],
        check=check,
        text=True,
        capture_output=True,
    )


def _ensure_label(label: str) -> None:
    _run_gh(
        [
            "label",
            "create",
            label,
            "--color",
            "0E8A16",
            "--description",
            "Upstream VieNeu SDK or Hugging Face model update",
            "--force",
        ],
        check=False,
    )


def _list_open_tracking_issues(label: str) -> list[dict[str, Any]]:
    proc = _run_gh(
        [
            "issue",
            "list",
            "--state",
            "open",
            "--label",
            label,
            "--limit",
            "10",
            "--json",
            "number,title,body",
        ]
    )
    issues = json.loads(proc.stdout or "[]")
    # Prefer an issue carrying our marker or title prefix if other issues share the label.
    matching = [
        item
        for item in issues
        if STATE_MARKER_RE.search(str(item.get("body") or ""))
        or str(item.get("title") or "").startswith(ISSUE_TITLE_PREFIX)
    ]
    return matching


def sync_github_issue(report: UpstreamReport, *, dry_run: bool = False) -> IssuePlan:
    """Create or update the single open GitHub tracking issue via ``gh``."""
    if not report.has_updates:
        return decide_issue_action([], report)
    open_issues = _list_open_tracking_issues(ISSUE_LABEL)
    plan = decide_issue_action(open_issues, report)
    if dry_run or plan.action in ("none", "noop"):
        return plan

    _ensure_label(ISSUE_LABEL)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False) as tmp:
        tmp.write(plan.body)
        body_path = tmp.name
    try:
        if plan.action == "create":
            _run_gh(
                [
                    "issue",
                    "create",
                    "--title",
                    plan.title,
                    "--label",
                    ISSUE_LABEL,
                    "--body-file",
                    body_path,
                ]
            )
        elif plan.action == "update" and plan.issue_number is not None:
            _run_gh(
                [
                    "issue",
                    "edit",
                    str(plan.issue_number),
                    "--title",
                    plan.title,
                    "--body-file",
                    body_path,
                ]
            )
            if plan.comment:
                _run_gh(["issue", "comment", str(plan.issue_number), "--body", plan.comment])
    finally:
        Path(body_path).unlink(missing_ok=True)
    return plan


# ── CLI entry point ─────────────────────────────────────────────────────────


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root containing pyproject.toml and src/ (default: repo root)",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON report to stdout")
    parser.add_argument(
        "--sync-issue",
        action="store_true",
        help="Create or update the single tracking GitHub Issue via gh CLI",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute issue action without mutating GitHub Issues",
    )
    parser.add_argument(
        "--summary-file",
        type=Path,
        default=None,
        help="Optional file to append a Markdown summary (e.g. $GITHUB_STEP_SUMMARY)",
    )
    parser.add_argument(
        "--fail-on-update",
        action="store_true",
        help="Exit with code 2 when an upstream update is available",
    )
    args = parser.parse_args(argv)

    pins = read_local_pins(args.repo_root)
    report = check_upstream(pins)
    plan: IssuePlan | None = None
    if args.sync_issue:
        plan = sync_github_issue(report, dry_run=args.dry_run)

    if args.summary_file is not None:
        with args.summary_file.open("a", encoding="utf-8") as fh:
            fh.write(render_step_summary(report, plan))

    if args.json:
        payload = report.to_dict()
        if plan is not None:
            payload["issue_plan"] = {
                "action": plan.action,
                "issue_number": plan.issue_number,
                "reason": plan.reason,
            }
        print(json.dumps(payload, indent=2))
    else:
        print(render_step_summary(report, plan))

    if args.fail_on_update and report.has_updates:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
