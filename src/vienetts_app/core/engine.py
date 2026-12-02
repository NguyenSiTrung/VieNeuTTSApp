"""TTSEngine: owns the single lazily-initialized Vieneu instance (§5, NFR-2).

Wraps the confirmed SDK contract (docs/spike-report.md §0). The factory is
injectable so unit tests run against a fake; production uses the real
``vieneu.Vieneu``. Lazy init and close are serialized by an internal lock;
synthesis itself stays single-owner by design — exactly one worker thread
owns an engine (plan §4), and ``close`` must run only after that thread has
stopped so no ORT call is ever torn down cross-thread (Windows crash audit
2026-09-07).

Voice persistence redirect (FR-3.4): the SDK's ``add_voice(save=True)`` writes
into site-packages; instead, cloned voices are merged back into
``tts._preset_voices`` from ``<voices_dir>/voices.json`` at init and persisted
via ``tts.save_voices(<voices_dir>/voices.json)`` (``persist_voices``).
"""

from __future__ import annotations

import contextlib
import gc
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol

import numpy as np

from vienetts_app.core.cuda_runtime import (
    CudaRuntimeLocation,
    ManagedCudaRuntimeError,
    RuntimeActivation,
    activate_cuda_runtime,
)
from vienetts_app.core.engine_profiles import (
    APP_SAMPLE_RATE,
    VIENEU,
    EngineId,
    EngineProfileError,
    get_capabilities,
)
from vienetts_app.core.models import _check_model_repo
from vienetts_app.core.streaming_resampler import StreamingResampler
from vienetts_app.core.synthesis_context import check_phoneme_dict
from vienetts_app.core.text_segmentation import (  # noqa: F401  (re-exported)
    DEFAULT_MAX_CHARS,
    QWEN_MAX_CHARS,
    segment_limit_for,
    split_text_for_profile,
    split_text_for_streaming,
    split_text_into_sentences,
    uses_cjk_boundaries,
)

if TYPE_CHECKING:
    from vienetts_app.core.model_manager import ManagedModelLocation
    from vienetts_app.core.models import Settings, VoiceOp
    from vienetts_app.core.synthesis_context import SynthesisContext
logger = logging.getLogger(__name__)

# Exception types whose meaning is "the weights are not available locally":
# verified in huggingface_hub 1.28.0 (see ModelsMissingError docstring).
# Imported LAZILY (the huggingface_hub.errors chain pulls requests/urllib3,
# ~116 ms of app cold start) — the classification only ever runs after a
# FAILED engine init, never on the startup path. Degrades to () when
# huggingface_hub is absent (defensive: it ships with vieneu today).
_HUB_WEIGHT_ERRORS: tuple[type[BaseException], ...] | None = None


def _hub_weight_errors() -> tuple[type[BaseException], ...]:
    global _HUB_WEIGHT_ERRORS
    if _HUB_WEIGHT_ERRORS is None:
        try:
            from huggingface_hub.errors import (
                EntryNotFoundError,
                LocalEntryNotFoundError,
                OfflineModeIsEnabled,
            )

            _HUB_WEIGHT_ERRORS = (
                EntryNotFoundError,
                LocalEntryNotFoundError,
                OfflineModeIsEnabled,
            )
        except ImportError:  # pragma: no cover - only on a stripped install
            _HUB_WEIGHT_ERRORS = ()
    return _HUB_WEIGHT_ERRORS


VOICES_FILENAME = "voices.json"
NANO_VOICES_FILENAME = "voices_nano.json"
_VIENEU_MODES = frozenset(("v3turbo", "v3nano"))


def voices_filename_for_mode(mode: str = "v3turbo") -> str:
    """Persisted voices JSON filename for ``mode`` (Turbo and Nano stay separate)."""
    return NANO_VOICES_FILENAME if mode == "v3nano" else VOICES_FILENAME


class TTSEngineError(RuntimeError):
    """Engine operation failed; message is user-actionable."""


class ModelsMissingError(TTSEngineError):
    """Lazy init failed because the model WEIGHTS ARE ABSENT, not broken.

    Raised by ``_ensure()`` when the ``Vieneu(...)`` factory fails with a
    shape that means "weights not downloaded / not on disk" rather than a
    generic engine fault. Shapes (verified against vieneu 3.3.0 +
    huggingface_hub 1.28.0, live repro with empty HF_HOME + HF_HUB_OFFLINE=1):

    - ``huggingface_hub.errors.LocalEntryNotFoundError`` — the ONNX engine's
      per-artifact ``hf_hub_download`` calls (``OnnxV3LiteEngine._fetch``)
      fail this way when the HF cache is missing and offline mode is on; its
      MRO is LocalEntryNotFoundError → FileNotFoundError → OSError.
    - bare ``FileNotFoundError`` — local-dir weight reads (config/graphs) on a
      path that was never fetched.
    - ``OfflineModeIsEnabled`` / other hub entry errors — defensive: hub may
      surface these directly from other code paths.

    STRING SEAM (FR-4.6c): the worker's ``error`` signal carries only
    ``str(exc)``, so every message STARTS WITH the stable prefix constant
    ``MODELS_MISSING_MARKER`` ("Model weights are missing"). Downstream UI
    must detect this case via :func:`is_models_missing` on the plain message
    and route to the "models missing" screen instead of a generic dialog.
    The message names the concrete fetch command (``python scripts/fetch_models.py``,
    confirmed against that script) and the HF_HOME/HF_HUB_OFFLINE envs because
    the SDK genuinely resolves weights through huggingface_hub cache lookups
    (docs/spike-report.md §6 strategy B).
    """


MODELS_MISSING_MARKER = "Model weights are missing"
FETCH_MODELS_COMMAND = "python scripts/fetch_models.py"


# How long the deferred ``auto`` resolution waits for an in-flight NVIDIA
# driver probe before falling back to ONNX. The probe itself is bounded by
# the nvidia-smi timeout (~8 s) plus scheduling slack.
_CUDA_GATE_WAIT_SECONDS = 12.0


def cuda_driver_error_message() -> str:
    """Actionable CUDA init failure; Windows adds the MSVC redist lead.

    A missing/outdated NVIDIA driver and a missing Visual C++ Redistributable
    surface identically (``OSError`` / ``DLL load failed`` while importing the
    native CUDA extensions), so on Windows the message names both fixes.
    """
    message = (
        "CUDA engine initialization failed. Verify that the NVIDIA driver supports "
        "CUDA 12.x, then retry or switch the backend to ONNX."
    )
    if sys.platform == "win32":
        message += (
            " On Windows with a good driver, this usually means the Microsoft "
            "Visual C++ Redistributable (x64) is missing — install the latest "
            "build, restart the app, and retry."
        )
    return message


def is_models_missing(message: str) -> bool:
    """True if ``message`` came from a :class:`ModelsMissingError`.

    Detection seam for the worker → UI error path, which carries only plain
    strings: every ModelsMissingError message starts with the marker constant.
    Anything else (including empty/generic text) is False.
    """
    return bool(message) and message.startswith(MODELS_MISSING_MARKER)


def _is_weights_missing_exception(exc: BaseException) -> bool:
    """Classify a factory exception as "model weights absent" vs generic fault.

    FileNotFoundError covers both the bare local-dir read failures AND
    ``LocalEntryNotFoundError`` (a FileNotFoundError subclass); the hub entry/
    offline classes cover shapes that are NOT FileNotFoundError subclasses.
    Deliberately narrow: PermissionError or connection errors alone stay
    generic TTSEngineError.
    """
    return isinstance(exc, (FileNotFoundError, *_hub_weight_errors()))


def _is_cuda_loader_import_error(exc: ImportError) -> bool:
    """Recognize native-loader failures without masking ordinary imports."""
    message = str(exc).lower()
    loader_failure = (
        "cannot open shared object file",
        "dll load failed",
        "specified module could not be found",
        "image not found",
    )
    cuda_library = ("cuda", "torch", "cudnn", "cublas")
    return any(marker in message for marker in loader_failure) and (
        any(marker in message for marker in cuda_library) or "while importing _c" in message
    )


def _models_missing_message(exc: BaseException, repo: str | None = None) -> str:
    source = "" if not repo else f" (configured repo: {repo})"
    if getattr(sys, "frozen", False):
        return (
            f"{MODELS_MISSING_MARKER}: the TTS model files were not found{source} ({exc}). "
            "Please download the official model in the app setup screen or import an offline pack."
        )
    return (
        f"{MODELS_MISSING_MARKER}: the TTS model files were not found in the local "
        f"Hugging Face cache{source} ({exc}). Fetch the offline bundle once with "
        f"`{FETCH_MODELS_COMMAND}` (run from the project root); to launch fully "
        f"offline, point HF_HOME at the bundled cache and set HF_HUB_OFFLINE=1."
    )


def resolve_model_source(
    settings: Settings,
    managed: ManagedModelLocation | None,
    *,
    managed_cuda: CudaRuntimeLocation | None = None,
    cuda_driver_ready: bool = False,
) -> tuple[str, ManagedModelLocation | None]:
    """Resolve (backend, managed_model) for engine construction.

    The downloaded CPU baseline serves clean machines without entering the
    uninstalled Torch path: ``auto`` + official source + ready install resolves
    to ``onnx`` with local paths. A ready managed CUDA runtime and verified
    NVIDIA driver resolve ``auto`` to torch without importing torch. Explicit
    ``torch`` or a custom ``model_repo`` never consumes the CPU baseline, even
    when it is ready.
    """
    backend = settings.backend
    if backend == "auto":
        backend = "torch" if managed_cuda is not None and cuda_driver_ready else "onnx"

    if managed is None:
        return backend, None
    if not settings.model_cache_enabled:
        return backend, None
    if settings.model_repo != "":
        return backend, None
    if backend != "onnx":
        return backend, None
    return backend, managed


# Serializes temporary process-global SDK/ORT monkey-patches (OnnxV3LiteEngine.__init__
# and onnxruntime.InferenceSession) across threads. Re-entrant because _ensure() nests
# _ort_session_tuning around _default_factory on the same thread.
_SDK_PATCH_LOCK = threading.RLock()


def _default_factory(**kwargs: Any) -> Any:
    from vieneu import Vieneu  # deferred: importing vieneu is not free

    codec_dir = kwargs.get("codec_dir")
    if codec_dir:
        from vieneu._v3_turbo_engine.onnx_runtime_lite import OnnxV3LiteEngine

        with _SDK_PATCH_LOCK:
            orig_init = OnnxV3LiteEngine.__init__

            def _patched_init(self: Any, *a: Any, **kw: Any) -> Any:
                if "codec_dir" not in kw or kw["codec_dir"] is None:
                    kw["codec_dir"] = codec_dir
                return orig_init(self, *a, **kw)

            OnnxV3LiteEngine.__init__ = _patched_init
            try:
                return Vieneu(**kwargs)
            finally:
                OnnxV3LiteEngine.__init__ = orig_init

    return Vieneu(**kwargs)


# ── ORT / BLAS tuning knobs (perf track 7.1) ────────────────────────────────
# The SDK builds every ONNX session from ONE shared SessionOptions: spinning
# off, inter-op 1, intra-op min(cpu//2, 8) (or ``threads``). These knobs are
# bench-gated: every default reproduces those options exactly, and a default
# flips only with evidence recorded in docs/performance/.

# The per-step sessions whose inputs are a token or two: the 1-layer local
# acoustic transformer runs n_vq times per frame, where intra-op fan-out costs
# more than it saves.
_STEP_SESSION_FILES = frozenset({"vieneu_acoustic_cached.onnx"})
_SPIN_KEY = "session.intra_op.allow_spinning"


@dataclass(frozen=True)
class OrtTuning:
    """ORT session options the SDK does not expose (intra threads = ``threads``)."""

    step_session_single_thread: bool = False  # per-step sessions → 1 intra thread
    spin_during_job: bool = False  # intra-op threads spin instead of sleeping
    blas_threads: int | None = None  # OpenBLAS/OMP/MKL cap; performance.apply_blas_thread_cap

    def __post_init__(self) -> None:
        for name in ("step_session_single_thread", "spin_during_job"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a bool")
        blas = self.blas_threads
        if blas is not None and (not isinstance(blas, int) or isinstance(blas, bool) or blas < 1):
            raise ValueError("blas_threads must be a positive integer or None")

    @property
    def is_default(self) -> bool:
        return self == OrtTuning()

    @property
    def patches_sessions(self) -> bool:
        return self.step_session_single_thread or self.spin_during_job


@contextlib.contextmanager
def _ort_session_tuning(tuning: OrtTuning | None) -> Iterator[None]:
    """Apply ``tuning`` to every ORT session created inside the block.

    Swaps ``onnxruntime.InferenceSession`` for the duration of the SDK
    construction only. The SDK's shared SessionOptions is adjusted per session
    and restored right after, since ORT copies the options when a session is
    built; every option the SDK set is otherwise preserved.
    """
    if tuning is None or not tuning.patches_sessions:
        yield
        return
    import onnxruntime as ort

    with _SDK_PATCH_LOCK:
        original = ort.InferenceSession

        def tuned_session(path: Any, sess_options: Any = None, *args: Any, **kwargs: Any) -> Any:
            if sess_options is None:
                return original(path, sess_options, *args, **kwargs)
            saved_threads = sess_options.intra_op_num_threads
            try:
                saved_spin: str | None = sess_options.get_session_config_entry(_SPIN_KEY)
            except RuntimeError:  # unset: ORT's own default (spinning on) applies
                saved_spin = None
            if tuning.spin_during_job:
                sess_options.add_session_config_entry(_SPIN_KEY, "1")
            if tuning.step_session_single_thread and Path(str(path)).name in _STEP_SESSION_FILES:
                sess_options.intra_op_num_threads = 1
            try:
                return original(path, sess_options, *args, **kwargs)
            finally:
                sess_options.intra_op_num_threads = saved_threads
                # An unset key cannot be removed again; "1" is ORT's default for it.
                sess_options.add_session_config_entry(_SPIN_KEY, saved_spin or "1")

        ort.InferenceSession = tuned_session
        try:
            yield
        finally:
            ort.InferenceSession = original


@contextlib.contextmanager
def _sdk_stream_chunk_frames(tts: Any, chunk_frames: int | None) -> Iterator[None]:
    """Make the SDK's frame-level stream use ``chunk_frames`` inside the block.

    ``vieneu.Vieneu.infer_stream`` drops unknown kwargs and on ONNX/CPU (or
    non-fused PyTorch) calls ``self.engine.infer_stream(...)`` without
    ``chunk_frames`` (default 25), so the cap is bound on an instance attribute
    that shadows the inner engine's method for this stream only.

    In ``vieneu>=3.7``, CUDA/PyTorch ``infer_stream`` routes through the fused
    continuous-batching scheduler (``_get_stream_scheduler``) when
    ``_fused_available()`` is True rather than calling ``inner.infer_stream``,
    so we leave the inner engine untouched on that path.
    """
    if chunk_frames is None:
        yield
        return
    fused_check = getattr(tts, "_fused_available", None)
    if str(getattr(tts, "backend", "")) == "pytorch" and callable(fused_check):
        with contextlib.suppress(Exception):
            if fused_check():
                yield
                return
    inner = getattr(tts, "engine", None)
    original = getattr(inner, "infer_stream", None) if inner is not None else None
    if not callable(original):
        yield
        return

    def capped(*args: Any, **kwargs: Any) -> Any:
        kwargs["chunk_frames"] = chunk_frames
        return original(*args, **kwargs)

    own = vars(inner).get("infer_stream") if hasattr(inner, "__dict__") else None
    try:
        inner.infer_stream = capped
    except AttributeError:  # slotted/frozen engine: keep the SDK's chunking
        yield
        return
    try:
        yield
    finally:
        if own is not None:
            inner.infer_stream = own
        else:
            with contextlib.suppress(AttributeError):
                del inner.infer_stream


@contextlib.contextmanager
def _nano_phoneme_dict_scope(
    mode: str, phoneme_dict: Mapping[str, str] | None
) -> Iterator[None]:
    """Apply ``phoneme_dict`` during ``v3nano`` synthesis (single-owner worker).

    ``vieneu 3.8.6`` forwards ``phoneme_dict`` natively in ``v3turbo``, while
    ``v3nano`` calls its module-level ``phonemize_text_with_emotions(chunk)``
    without forwarding ``phoneme_dict``. Wrapping that binding for the call
    keeps pronunciation overrides working identically across both VieNeu modes.
    """
    if mode != "v3nano" or not phoneme_dict:
        yield
        return
    try:
        from vieneu import v3nano as _v3nano
    except ImportError:
        yield
        return
    original = getattr(_v3nano, "phonemize_text_with_emotions", None)
    if not callable(original):
        yield
        return
    overrides = dict(phoneme_dict)

    def _patched(text: str, *args: Any, **kwargs: Any) -> str:
        kwargs.setdefault("phoneme_dict", overrides)
        return original(text, *args, **kwargs)

    with _SDK_PATCH_LOCK:
        _v3nano.phonemize_text_with_emotions = _patched
        try:
            yield
        finally:
            _v3nano.phonemize_text_with_emotions = original


def _strip_pad_frame(codes: np.ndarray | None) -> np.ndarray | None:
    """Drop legacy trailing encoder pad frame (codebook-0 == 455, #198)."""
    if codes is None:
        return None
    try:
        from vieneu_utils.core_utils import strip_encoder_pad_frame
    except ImportError:
        return codes
    return np.asarray(strip_encoder_pad_frame(codes), dtype=np.int64)


def _resample_stream(
    chunks: Iterator[np.ndarray], src_rate: int, dst_rate: int = APP_SAMPLE_RATE
) -> Iterator[np.ndarray]:
    """Stream-resample chunks from ``src_rate`` to ``dst_rate`` without clicks."""
    if src_rate == dst_rate:
        yield from chunks
        return
    resampler = StreamingResampler(src_rate, dst_rate)
    for raw in chunks:
        arr = np.ascontiguousarray(raw, dtype=np.float32)
        if arr.size == 0:
            continue
        out = resampler.push(arr)
        if out.size:
            yield out
    tail = resampler.flush()
    if tail.size:
        yield tail


def _resample_waveform(
    wav: np.ndarray, src_rate: int, dst_rate: int = APP_SAMPLE_RATE
) -> np.ndarray:
    """Resample one whole mono float32 waveform from ``src_rate`` to ``dst_rate``."""
    arr = np.ascontiguousarray(wav, dtype=np.float32)
    if src_rate == dst_rate or arr.size == 0:
        return arr
    resampler = StreamingResampler(src_rate, dst_rate)
    parts = [part for part in (resampler.push(arr), resampler.flush()) if part.size]
    return np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)


# A short phrase with a number and a date so prewarm exercises the normalizer's
# verbalization rules as well as the G2P lexicon (perf_hardening FR-1.5).
WARM_TEXT_PHRASE = "Xin chào, hôm nay là ngày 9 tháng 10 năm 2026."


def _warm_sdk_text_pipeline(phrase: str) -> list[str]:
    """Run ``phrase`` through the SDK text front end that ``infer_stream`` uses.

    The default ``Vieneu()`` mode (v3 Turbo) normalizes with
    ``normalize_to_chunks_v3`` and phonemizes each chunk with
    ``phonemize_text_with_emotions``; both build lazy module-level singletons
    (normalizer, SEA G2P pipeline) whose first use costs ~190 ms. Calling the
    same functions here moves that cost into the background prewarm.
    """
    from vieneu_utils.phonemize_text import (
        normalize_to_chunks_v3,
        phonemize_text_with_emotions,
    )

    return [phonemize_text_with_emotions(chunk) for chunk in normalize_to_chunks_v3(phrase)]


def _default_asset_path(mode: str = "v3turbo") -> Path:
    from vieneu import __file__ as vieneu_file  # deferred import

    filename = "voices_v3_nano.json" if mode == "v3nano" else "voices_v3_turbo.json"
    return Path(vieneu_file).parent / "assets" / filename


def _featured_rank(entry: Mapping[str, Any]) -> int | None:
    raw = entry.get("featured")
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        rank = int(raw)
    except (TypeError, ValueError):
        return None
    return rank if rank > 0 else None


@lru_cache(maxsize=8)
def _cached_presets(path_str: str, mtime_ns: int, size: int) -> dict[str, dict[str, Any]]:
    """(path, mtime, size)-keyed parse cache behind _read_voices_json."""
    return _parse_voices_json(Path(path_str))


def _parse_voices_json(path: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Ignoring unreadable voices file %s (%s)", path, exc)
        return {}
    if not isinstance(data, dict):
        logger.warning("Ignoring malformed voices file %s (not a JSON object)", path)
        return {}
    presets = data.get("presets")
    if not isinstance(presets, dict):
        logger.warning("Ignoring voices file %s (missing/invalid 'presets')", path)
        return {}
    return {str(name): entry for name, entry in presets.items() if isinstance(entry, dict)}


def _read_voices_json(path: Path) -> dict[str, dict[str, Any]]:
    """Read a voices JSON file → its ``presets`` dict; {} on any problem.

    Missing file, corrupt JSON, or a non-dict payload all degrade to an empty
    dict with a logged warning — the catalog/persistence layer must never take
    the app down (FR-3.4, NFR-3 robustness). Parsed results are cached per
    (path, mtime, size): startup reads the SDK asset twice (catalog build +
    clone-name filter), and every write path is an atomic replace that bumps
    the mtime — so callers always observe the latest content. Callers must
    treat the returned dict as read-only (it is shared).
    """
    try:
        stat = path.stat()
    except OSError:
        return {}
    return _cached_presets(str(path), stat.st_mtime_ns, stat.st_size)


def preset_voices(
    asset_path: Path | None = None, *, mode: str = "v3turbo"
) -> list[dict[str, str]]:
    """Return the SDK preset catalog WITHOUT initializing any model (FR-3.1).

    Reads the vieneu 3.8.6 asset JSON (``voices_v3_turbo.json`` or
    ``voices_v3_nano.json``; path injectable for tests) and returns one
    ``{"name", "description", "gender", "style"}`` dict per preset, editors'
    picks (``featured`` 1..N) first and then the remaining presets in asset
    order. Missing or corrupt asset → empty list + logged warning.
    """
    path = _default_asset_path(mode) if asset_path is None else Path(asset_path)
    presets = _read_voices_json(path)
    ordered = sorted(
        presets.items(),
        key=lambda kv: (_featured_rank(kv[1]) is None, _featured_rank(kv[1]) or 0),
    )
    return [
        {
            "name": name,
            "description": str(entry.get("description") or ""),
            "gender": str(entry.get("gender") or ""),
            "style": str(entry.get("style") or "") if isinstance(entry.get("style"), str) else "",
        }
        for name, entry in ordered
    ]


def featured_voice_ranks(
    asset_path: Path | None = None, *, mode: str = "v3turbo"
) -> dict[str, int]:
    """Return ``{preset_name: featured_rank}`` for editors' picks in the asset."""
    path = _default_asset_path(mode) if asset_path is None else Path(asset_path)
    presets = _read_voices_json(path)
    ranks: dict[str, int] = {}
    for name, entry in presets.items():
        rank = _featured_rank(entry)
        if rank is not None:
            ranks[name] = rank
    return ranks


def voice_aliases(asset_path: Path | None = None, *, mode: str = "v3turbo") -> dict[str, str]:
    """Return ``{alias: canonical_preset_name}`` from the SDK asset JSON."""
    path = _default_asset_path(mode) if asset_path is None else Path(asset_path)
    presets = _read_voices_json(path)
    aliases: dict[str, str] = {}
    for name, entry in presets.items():
        raw_aliases = entry.get("aliases")
        if not isinstance(raw_aliases, list):
            continue
        for alias in raw_aliases:
            if isinstance(alias, str) and alias and alias != name and alias not in presets:
                aliases[alias] = name
    return aliases


def resolve_voice_alias(
    name: str, asset_path: Path | None = None, *, mode: str = "v3turbo"
) -> str:
    """Resolve a renamed SDK preset alias (e.g. ``"Minh Quân"`` → ``"Hải Đăng"``)."""
    if not name:
        return name
    return voice_aliases(asset_path, mode=mode).get(name, name)


def _preset_names(asset_path: Path | None = None, *, mode: str = "v3turbo") -> set[str]:
    names = {entry["name"] for entry in preset_voices(asset_path, mode=mode)}
    names.update(voice_aliases(asset_path, mode=mode).keys())
    return names


def saved_voice_names(
    voices_dir: str | Path, asset_path: Path | None = None, *, mode: str = "v3turbo"
) -> list[str]:
    """Names in ``<voices_dir>/voices*.json`` that are NOT SDK preset names or aliases.

    Lets the UI list cloned voices WITHOUT initializing the engine (NFR-3.1);
    order is preserved. Any read problem → empty list (see _read_voices_json).
    """
    persisted = _read_voices_json(Path(voices_dir) / voices_filename_for_mode(mode))
    sdk_names = _preset_names(asset_path, mode=mode)
    return [name for name in persisted if name not in sdk_names]


class TTSEngine:
    """Thin wrapper enforcing single-instance ownership + actionable errors."""

    def __init__(
        self,
        backend: str = "auto",
        precision: str = "int8",
        factory: Callable[..., Any] | None = None,
        voices_dir: str | Path | None = None,
        threads: int | None = None,
        max_batch_size: int | None = None,
        model_repo: str | None = None,
        managed_model: ManagedModelLocation | None = None,
        cuda_runtime: CudaRuntimeLocation | None = None,
        cuda_driver_state: Callable[[], bool | None] | None = None,
        cuda_gate_timeout: float = _CUDA_GATE_WAIT_SECONDS,
        ort_tuning: OrtTuning | None = None,
        export_chunk_frames: int | None = None,
        export_batch_size: int | None = None,
        mode: str = "v3turbo",
        phoneme_dict: Mapping[str, str] | None = None,
    ) -> None:
        if mode not in _VIENEU_MODES:
            raise ValueError(f"mode must be one of {sorted(_VIENEU_MODES)}, got {mode!r}")
        if threads is not None and (
            not isinstance(threads, int) or isinstance(threads, bool) or threads < 0
        ):
            raise ValueError("threads must be a non-negative integer or None")
        if cuda_gate_timeout < 0:
            raise ValueError("cuda_gate_timeout must be >= 0")
        if export_chunk_frames is not None and (
            not isinstance(export_chunk_frames, int)
            or isinstance(export_chunk_frames, bool)
            or export_chunk_frames < 1
        ):
            raise ValueError("export_chunk_frames must be a positive integer or None")
        if export_batch_size is not None and (
            not isinstance(export_batch_size, int)
            or isinstance(export_batch_size, bool)
            or export_batch_size < 1
        ):
            raise ValueError("export_batch_size must be a positive integer or None")
        if max_batch_size is not None and (
            not isinstance(max_batch_size, int)
            or isinstance(max_batch_size, bool)
            or max_batch_size < 1
        ):
            raise ValueError("max_batch_size must be a positive integer or None")
        # Backbone HF repo override ("" / None → SDK default official repo);
        # validated here too so a bad value fails fast at the engine seam.
        if model_repo is not None:
            _check_model_repo(model_repo)
        self._mode = mode
        self._phoneme_dict: dict[str, str] = (
            check_phoneme_dict(phoneme_dict) if phoneme_dict else {}
        )
        self._factory = factory or _default_factory
        self._ort_tuning = ort_tuning
        # Codec chunk cap for export streams (perf 7.2); None = the SDK's own.
        self._export_chunk_frames = export_chunk_frames
        # Segments per SDK infer_batch call for PyTorch exports (perf 7.3);
        # None = off, every segment streams on its own.
        self._export_batch_size = export_batch_size
        if mode == "v3nano":
            self._init_kwargs: dict[str, Any] = {"mode": "v3nano"}
            if threads is not None:
                self._init_kwargs["threads"] = threads
            self._managed_model = None
            self._model_repo = ""
            self._cuda_runtime = None
            self._cuda_driver_state = None
        else:
            self._init_kwargs = {"backend": backend, "precision": precision}
            if threads is not None:
                self._init_kwargs["threads"] = threads
            if max_batch_size is not None:
                self._init_kwargs["max_batch_size"] = max_batch_size
            self._managed_model = managed_model
            if managed_model is not None:
                self._init_kwargs["backbone_repo"] = str(managed_model.backbone_dir)
                self._init_kwargs["onnx_dir"] = str(managed_model.onnx_dir)
                self._init_kwargs["codec_dir"] = str(managed_model.codec_dir)
            elif model_repo:
                self._init_kwargs["backbone_repo"] = model_repo
            self._model_repo = model_repo or ""
            self._cuda_runtime = cuda_runtime
            self._cuda_driver_state = cuda_driver_state
        self._cuda_gate_timeout = float(cuda_gate_timeout)
        self._cuda_activation: RuntimeActivation | None = None
        self._tts: Any = None
        # Serializes lazy init vs close (Windows crash audit 2026-09-07):
        # without it two threads racing first use build two Vieneu instances
        # (~800 MB each) and a close racing init can tear down ORT mid-call.
        self._init_lock = threading.Lock()
        self._voices_dir = None if voices_dir is None else Path(voices_dir)

    # ── lifecycle ───────────────────────────────────────────────────────────

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def phoneme_dict(self) -> dict[str, str]:
        return dict(self._phoneme_dict)

    def set_phoneme_dict(self, phoneme_dict: Mapping[str, str] | None) -> None:
        """Update default pronunciation overrides used when a call gives none."""
        self._phoneme_dict = check_phoneme_dict(phoneme_dict) if phoneme_dict else {}

    def _effective_phoneme_dict(
        self, override: Mapping[str, str] | None
    ) -> dict[str, str] | None:
        if override is not None:
            cleaned = check_phoneme_dict(override)
            return cleaned or None
        return dict(self._phoneme_dict) if self._phoneme_dict else None

    @property
    def is_initialized(self) -> bool:
        return self._tts is not None

    @property
    def sample_rate(self) -> int:
        if self._tts is None:
            raise TTSEngineError("engine is not initialized; run a request first")
        if self._mode == "v3nano":
            return APP_SAMPLE_RATE
        return int(self._tts.sample_rate)

    @property
    def backend(self) -> str:
        self._ensure()
        return str(self._tts.backend)

    def initialize(self) -> None:
        """Load the configured VieNeu engine without running synthesis."""
        self._ensure()

    def warm_text_pipeline(self) -> None:
        """Warm text normalization + phonemization (no synthesis).

        A no-op until the model has loaded: prewarm calls this right after
        :meth:`initialize`, and warming text alone must never trigger the
        model load itself. No audio is synthesized — a discarded synthesis
        would hold the worker for a full model pass before the first job.
        """
        if self._tts is None:
            return
        _warm_sdk_text_pipeline(WARM_TEXT_PHRASE)

    def close(self) -> None:
        """Release the Vieneu instance; MUST run after the owning worker stops.

        The lock serializes close against a racing lazy init, but it cannot
        make teardown safe against a CONCURRENT synthesis call — the ORT
        session must never be destroyed on one thread while another thread
        is inside it. Callers stop the worker thread first (AppController
        retires the worker before closing its engine) and only then close.
        """
        with self._init_lock:
            if self._tts is not None:
                try:
                    self._tts.close()
                except Exception:  # noqa: BLE001 - shutdown must not raise
                    logger.exception("error closing Vieneu instance")
                finally:
                    self._tts = None
                    gc.collect()

    def _ensure(self) -> Any:
        if self._tts is not None:
            return self._tts
        with self._init_lock:
            if self._tts is not None:
                return self._tts
            from vienetts_app import ensure_windowed_stdio

            ensure_windowed_stdio()
            if self._init_kwargs.get("backend") == "auto":
                self._resolve_auto_backend()
            if self._init_kwargs.get("backend") == "torch":
                if self._cuda_runtime is None:
                    raise TTSEngineError(
                        "The managed CUDA runtime is not installed. Install the CUDA runtime "
                        "in Settings or switch the backend to onnx (CPU)."
                    )
                try:
                    self._cuda_activation = activate_cuda_runtime(self._cuda_runtime)
                except ManagedCudaRuntimeError as exc:
                    raise TTSEngineError(
                        "The managed CUDA runtime is unavailable or corrupt. Install the CUDA "
                        "runtime again in Settings or switch the backend to ONNX."
                    ) from exc
            try:
                with _ort_session_tuning(self._ort_tuning):
                    tts = self._factory(**self._init_kwargs)
            except ModuleNotFoundError as exc:
                if "torch" in str(exc):
                    if getattr(sys, "frozen", False):
                        # Packaged build: there is no pip/venv to install into.
                        # A CPU-only bundle simply has no torch; a CUDA bundle
                        # hitting this has a broken torch import (driver too
                        # old for cu128 is the usual cause).
                        raise TTSEngineError(
                            "This VieNeuTTS build cannot use the NVIDIA CUDA engine. "
                            "Switch the backend to ONNX (CPU) in Settings, update your "
                            "NVIDIA driver if you use the CUDA download, or install the "
                            "CPU version of the app."
                        ) from exc
                    if self._cuda_runtime is not None:
                        # Activation verified the runtime files, so a missing
                        # torch module means the managed runtime itself is
                        # incomplete or corrupt — the system Python is never
                        # consulted for the CUDA engine (managed-runtime-only
                        # by design).
                        raise TTSEngineError(
                            "The managed CUDA runtime is incomplete or corrupt: torch "
                            "could not be imported from it. Reinstall the CUDA runtime "
                            "in Settings or switch the backend to ONNX (CPU)."
                        ) from exc
                raise TTSEngineError(f"Engine initialization failed: {exc}") from exc
            except Exception as exc:
                if _is_weights_missing_exception(exc):
                    # Weights absent (missing/offline HF cache, FR-4.6c) — a
                    # distinct actionable case, not a generic engine fault.
                    repo_hint = (
                        "pnnbao-ump/VieNeu-TTS-v3-Nano"
                        if self._mode == "v3nano"
                        else (self._model_repo or None)
                    )
                    raise ModelsMissingError(_models_missing_message(exc, repo=repo_hint)) from exc
                if self._init_kwargs.get("backend") == "torch" and (
                    isinstance(exc, OSError)
                    or (isinstance(exc, ImportError) and _is_cuda_loader_import_error(exc))
                ):
                    raise TTSEngineError(cuda_driver_error_message()) from exc
                raise TTSEngineError(f"Engine initialization failed: {exc}") from exc
            logger.info("Vieneu initialized with %s", self._init_kwargs)
            if self._voices_dir is not None:
                try:
                    self._merge_persisted_voices(tts)
                except Exception:
                    with contextlib.suppress(Exception):
                        close = getattr(tts, "close", None)
                        if callable(close):
                            close()
                    raise
            self._tts = tts
            return self._tts

    def _resolve_auto_backend(self) -> None:
        """Resolve ``auto`` at first init, once the driver probe has landed.

        The controller hands ``auto`` here unresolved only while the NVIDIA
        driver probe is still in flight (a ready managed runtime with the
        probe pending). Resolving now — after a bounded wait for that probe —
        keeps a slow ``nvidia-smi`` from pinning the whole session to ONNX.
        """
        backend = (
            "torch" if self._cuda_runtime is not None and self._cuda_driver_ready() else "onnx"
        )
        self._init_kwargs["backend"] = backend
        if backend == "torch" and self._managed_model is not None:
            # The managed CPU baseline only configures the ONNX engine; the
            # torch path uses the standard backbone source (mirrors
            # resolve_model_source: a torch backend never consumes the baseline).
            for key in ("backbone_repo", "onnx_dir", "codec_dir"):
                self._init_kwargs.pop(key, None)

    def _cuda_driver_ready(self) -> bool:
        """Bounded wait for the injected driver-state gate; None = still pending."""
        if self._cuda_driver_state is None:
            return False
        deadline = time.monotonic() + self._cuda_gate_timeout
        while True:
            try:
                state = self._cuda_driver_state()
            except Exception:  # noqa: BLE001 - a broken gate means "not ready"
                return False
            if state is not None:
                return bool(state)
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _merge_persisted_voices(self, tts: Any) -> None:
        """Re-inject persisted cloned voices after (re)initialization (FR-3.4).

        PRIVATE-ATTR COUPLING: vieneu 3.8.6 (pinned) exposes the live voice
        registry as ``tts._preset_voices`` and offers no public API to load
        voices from a custom path. Names already registered by the SDK (or
        resolving to a preset alias) win — persisted entries never clobber live
        presets. For v3 Turbo, restored ``codes`` are sanitized with
        ``strip_encoder_pad_frame`` to drop the legacy 455 encoder pad frame
        (#198). For v3 Nano, ``style`` (``[50, 256]`` float32) is restored from
        ``voices_nano.json`` so Turbo and Nano clones stay isolated.
        """
        assert self._voices_dir is not None
        persisted = _read_voices_json(self._voices_dir / voices_filename_for_mode(self._mode))
        if not persisted:
            return
        registry = getattr(tts, "_preset_voices", None)
        if not isinstance(registry, dict):
            logger.warning(
                "Skipping persisted voices from %s (SDK registry unavailable)",
                self._voices_dir,
            )
            return
        aliases = getattr(tts, "_voice_aliases", None)
        alias_names = set(aliases.keys()) if isinstance(aliases, dict) else set()
        injected = 0
        for name, entry in persisted.items():
            if name in registry or name in alias_names:
                continue
            try:
                emb = entry.get("speaker_emb")
                if emb is not None and not isinstance(emb, list):
                    raise TypeError(f"speaker_emb must be a list, got {type(emb).__name__}")
                speaker_emb = None if emb is None else np.asarray(emb, dtype=np.float32)
                if self._mode == "v3nano":
                    raw_style = entry.get("style")
                    if raw_style is None:
                        raw_style = entry.get("codes")
                    if raw_style is not None and not isinstance(raw_style, list):
                        raise TypeError(
                            f"style must be a list for v3nano, got {type(raw_style).__name__}"
                        )
                    style_arr = (
                        None if raw_style is None else np.asarray(raw_style, dtype=np.float32)
                    )
                    registry[name] = {
                        "description": str(entry.get("description") or ""),
                        "gender": str(entry.get("gender") or ""),
                        "style": style_arr,
                        "codes": style_arr,
                        "speaker_emb": speaker_emb,
                        "podcast": True,
                    }
                else:
                    codes = entry.get("codes")
                    if codes is not None and not isinstance(codes, list):
                        raise TypeError(f"codes must be a list, got {type(codes).__name__}")
                    voice_codes = (
                        None
                        if codes is None
                        else _strip_pad_frame(np.asarray(codes, dtype=np.int64))
                    )
                    registry[name] = {
                        "description": str(entry.get("description") or ""),
                        "gender": str(entry.get("gender") or ""),
                        "style": str(entry.get("style") or ""),
                        "speaker_emb": speaker_emb,
                        "codes": voice_codes,
                    }
            except (TypeError, ValueError, OverflowError) as exc:
                logger.warning(
                    "Skipping corrupt persisted voice %r from %s (%s)",
                    name,
                    self._voices_dir,
                    exc,
                )
                continue
            injected += 1
        if injected:
            logger.info("Restored %d persisted voice(s) from %s", injected, self._voices_dir)

    def persist_voices(self) -> Path:
        """Write ALL current voices to ``<voices_dir>/voices*.json`` (FR-3.4).

        Redirects the SDK's default (site-packages) persistence into app data.
        Requires an initialized engine (voices only exist once the SDK has
        loaded its presets) and a configured ``voices_dir``; raises
        TTSEngineError otherwise. Returns the written path.
        """
        if self._tts is None:
            raise TTSEngineError("engine is not initialized; run a request first")
        if self._voices_dir is None:
            raise TTSEngineError("persist_voices requires a configured voices_dir")
        path = self._voices_dir / voices_filename_for_mode(self._mode)
        # Atomic (temp + os.replace, same pattern as settings.py): the SDK's
        # save_voices writes the live file directly, so a crash/quit mid-write
        # would truncate voices.json — and _read_voices_json then degrades to
        # {}, silently wiping every cloned voice on the next start.
        temp = path.with_name(path.name + ".tmp")
        try:
            self._voices_dir.mkdir(parents=True, exist_ok=True)
            self._tts.save_voices(str(temp))
            for attempt in range(4):
                try:
                    os.replace(temp, path)
                    break
                except PermissionError:
                    if attempt == 3:
                        raise
                    time.sleep(0.05)
        except Exception as exc:
            with contextlib.suppress(OSError):
                temp.unlink(missing_ok=True)
            raise TTSEngineError(f"persist_voices failed: {exc}") from exc
        return path

    def _run(self, op: str, fn: Callable[[Any], Any]) -> Any:
        tts = self._ensure()
        try:
            return fn(tts)
        except TTSEngineError:
            raise
        except Exception as exc:
            raise TTSEngineError(f"{op} failed: {exc}") from exc

    # ── synthesis (confirmed contract) ──────────────────────────────────────

    def infer(
        self,
        text: str,
        voice: str | None = None,
        ref_audio: str | None = None,
        temperature: float | None = None,
        top_k: int | None = None,
        silence_p: float | None = None,
        speed: float | None = None,
        phoneme_dict: Mapping[str, str] | None = None,
    ) -> np.ndarray:
        effective_phonemes = self._effective_phoneme_dict(phoneme_dict)
        kwargs: dict[str, Any] = {
            "voice": voice,
            "ref_audio": ref_audio,
            "temperature": temperature,
            "top_k": top_k,
            "show_progress": False,
        }
        if silence_p is not None:
            kwargs["silence_p"] = silence_p
        if effective_phonemes and self._mode != "v3nano":
            kwargs["phoneme_dict"] = effective_phonemes

        def _call(tts: Any) -> np.ndarray:
            with _nano_phoneme_dict_scope(self._mode, effective_phonemes):
                raw = tts.infer(text, **kwargs)
            src_rate = int(getattr(tts, "sample_rate", APP_SAMPLE_RATE))
            if self._mode == "v3nano" and src_rate != APP_SAMPLE_RATE:
                return _resample_waveform(raw, src_rate, APP_SAMPLE_RATE)
            return raw

        wav = self._run("infer", _call)
        if speed is not None and abs(speed - 1.0) >= 1e-3:
            from vienetts_app.core.audio import time_stretch_audio

            wav = time_stretch_audio(wav, rate=speed)
        return wav

    def infer_stream(
        self,
        text: str,
        voice: str | None = None,
        temperature: float | None = None,
        *,
        export: bool = False,
        phoneme_dict: Mapping[str, str] | None = None,
    ) -> Iterator[np.ndarray]:
        """Stream ``text``; ``export`` marks a job with no live listener.

        An export stream asks the SDK for ``export_chunk_frames``-frame codec
        chunks when that knob is set (perf track 7.2). Live streams always
        keep the SDK's own low-latency chunking. For ``v3nano`` (24 kHz
        native), output chunks are resampled to 48 kHz so downstream playback
        and artifact writing always see one sample rate.
        """
        tts = self._ensure()
        chunk_frames = self._export_chunk_frames if export else None
        effective_phonemes = self._effective_phoneme_dict(phoneme_dict)
        stream_kwargs: dict[str, Any] = {"voice": voice, "temperature": temperature}
        if effective_phonemes and self._mode != "v3nano":
            stream_kwargs["phoneme_dict"] = effective_phonemes
        src_rate = int(getattr(tts, "sample_rate", APP_SAMPLE_RATE))
        try:
            with (
                _sdk_stream_chunk_frames(tts, chunk_frames),
                _nano_phoneme_dict_scope(self._mode, effective_phonemes),
            ):
                stream = tts.infer_stream(text, **stream_kwargs)
                if self._mode == "v3nano" and src_rate != APP_SAMPLE_RATE:
                    yield from _resample_stream(stream, src_rate, APP_SAMPLE_RATE)
                else:
                    yield from stream
        except Exception as exc:
            raise TTSEngineError(f"infer_stream failed: {exc}") from exc

    def infer_export_segments(
        self,
        texts: Sequence[str],
        voice: str | None = None,
        temperature: float | None = None,
        *,
        phoneme_dict: Mapping[str, str] | None = None,
    ) -> Iterator[tuple[int, np.ndarray]]:
        """``(segment index, audio)`` for an export job's segments, in order.

        With ``export_batch_size`` set and the SDK on its PyTorch backend,
        segments go through the SDK's batch-native ``infer_batch`` in groups
        of at most that many, one whole waveform per segment (perf track
        7.3). Otherwise — ONNX, whose ``infer_batch`` only runs sequentially,
        or the flag off — each segment streams on its own export stream.
        """
        tts = self._ensure()
        size = self._export_batch_size
        if size is None or str(getattr(tts, "backend", "")) != "pytorch":
            for index, text in enumerate(texts):
                for chunk in self.infer_stream(
                    text,
                    voice,
                    temperature,
                    export=True,
                    phoneme_dict=phoneme_dict,
                ):
                    yield index, chunk
            return
        effective_phonemes = self._effective_phoneme_dict(phoneme_dict)
        kwargs: dict[str, Any] = {"voice": voice}
        if temperature is not None:
            kwargs["temperature"] = temperature
        if effective_phonemes:
            kwargs["phoneme_dict"] = effective_phonemes
        segments = list(texts)
        for start in range(0, len(segments), size):
            group = segments[start : start + size]
            try:
                wavs = tts.infer_batch(group, **kwargs)
            except Exception as exc:
                raise TTSEngineError(f"infer_batch failed: {exc}") from exc
            for offset, wav in enumerate(wavs):
                yield start + offset, np.ascontiguousarray(wav, dtype=np.float32)

    def infer_stream_chunked(
        self,
        text: str,
        voice: str | None = None,
        temperature: float | None = None,
        max_chars: int | None = None,
        *,
        phoneme_dict: Mapping[str, str] | None = None,
    ) -> Iterator[np.ndarray]:
        """Stream ``text`` as ONE continuous chunk stream, synthesized per
        :func:`split_text_for_streaming` segment (FR-4.6d).

        Each segment is dispatched to ``tts.infer_stream`` separately and its
        chunks yielded straight through (no accumulation beyond one chunk),
        so the largest single SDK workload is bounded by the segment cap
        instead of document length — keeping ONNX Runtime's arena plateau in
        check for long documents (bead VieNeuTTSApp-u5c, §18 budget < 2 GB).
        """
        self._ensure()
        limit = DEFAULT_MAX_CHARS if max_chars is None else max_chars
        for segment in split_text_for_streaming(text, max_chars=limit):
            yield from self.infer_stream(
                segment,
                voice=voice,
                temperature=temperature,
                phoneme_dict=phoneme_dict,
            )

    def infer_batch(
        self,
        texts: Sequence[str],
        voice: str | None = None,
        *,
        phoneme_dict: Mapping[str, str] | None = None,
    ) -> list[np.ndarray]:
        """Synthesize each text via the bounded chunked streaming path.

        The old delegation to ``tts.infer_batch`` handed the SDK the whole
        list at once, so one batch sized the single largest ORT workload and
        grew the never-shrinking arena with batch size (Windows crash audit
        2026-09-07). Each text now streams per
        :func:`split_text_for_streaming` segment and concatenates only that
        text's chunks — per-text materialization is inherent to the return
        contract, but the SDK-side workload stays bounded by the segment cap.
        """
        tts = self._ensure()
        effective_phonemes = self._effective_phoneme_dict(phoneme_dict)
        stream_kwargs: dict[str, Any] = {"voice": voice}
        if effective_phonemes and self._mode != "v3nano":
            stream_kwargs["phoneme_dict"] = effective_phonemes
        src_rate = int(getattr(tts, "sample_rate", APP_SAMPLE_RATE))
        out: list[np.ndarray] = []
        try:
            for text in list(texts):
                parts: list[np.ndarray] = []
                for segment in split_text_for_streaming(text) or [text]:
                    with _nano_phoneme_dict_scope(self._mode, effective_phonemes):
                        stream = tts.infer_stream(segment, **stream_kwargs)
                        if self._mode == "v3nano" and src_rate != APP_SAMPLE_RATE:
                            stream = _resample_stream(stream, src_rate, APP_SAMPLE_RATE)
                        for chunk in stream:
                            parts.append(np.ascontiguousarray(chunk, dtype=np.float32))
                out.append(np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32))
        except TTSEngineError:
            raise
        except Exception as exc:
            raise TTSEngineError(f"infer_batch failed: {exc}") from exc
        return out

    # ── voices / cleanup / export ───────────────────────────────────────────

    def list_voices(self) -> list[tuple[str, str]]:
        return self._run("list_voices", lambda tts: list(tts.list_preset_voices()))

    def add_voice(
        self, name: str, ref_clip: str | Path, *, denoise: bool = True, save: bool = False
    ) -> str:
        clean_name = str(name).strip()
        if not clean_name:
            raise TTSEngineError("Tên giọng không được để trống")
        return self._run(
            "add_voice",
            lambda tts: tts.add_voice(clean_name, str(ref_clip), denoise=denoise, save=save),
        )

    def remove_voice(self, name: str, *, save: bool = False) -> None:
        self._run("remove_voice", lambda tts: tts.remove_voice(name, save=save))

    def denoise(
        self, clip: str | Path, out_path: str | Path | None = None, max_seconds: float | None = None
    ) -> tuple[np.ndarray, int]:
        def _call(tts: Any) -> tuple[np.ndarray, int]:
            denoise_fn = getattr(tts, "denoise", None)
            if callable(denoise_fn):
                return denoise_fn(
                    str(clip),
                    out_path=None if out_path is None else str(out_path),
                    max_seconds=max_seconds,
                )
            # V3NanoVieNeuTTS exposes its denoiser on the inner ONNX engine.
            inner = getattr(tts, "engine", None)
            getter = getattr(inner, "_get_denoiser", None)
            denoiser = getter() if callable(getter) else getattr(inner, "denoiser", None)
            if denoiser is None:
                raise RuntimeError("Denoiser is unavailable on this backend.")
            import soundfile as sf

            wav, sr = sf.read(str(clip), dtype="float32", always_2d=False)
            if getattr(wav, "ndim", 1) > 1:
                wav = wav.mean(axis=1)
            wav = np.asarray(wav, dtype=np.float32)
            if max_seconds and len(wav) > int(max_seconds * sr):
                wav = wav[: int(max_seconds * sr)]
            clean = np.asarray(denoiser.denoise(wav, sr), dtype=np.float32)
            if out_path is not None:
                sf.write(str(out_path), clean, 44100)
            return clean, 44100

        return self._run("denoise", _call)

    def save(self, audio: np.ndarray, path: str | Path) -> None:
        if self._mode == "v3nano":
            from vienetts_app.core.audio import write_wav_file

            self._run("save", lambda _tts: write_wav_file(path, audio, APP_SAMPLE_RATE))
            return
        self._run("save", lambda tts: tts.save(audio, str(path)))


# ── engine-provider seam (Task 3.4) ─────────────────────────────────────────


class EngineProviderError(RuntimeError):
    """The engine selected for a job cannot serve it; the message is actionable."""


class EngineProvider(Protocol):
    """One engine profile's synthesis seam for the inference worker.

    The worker resolves a provider ONCE per job from the job's immutable
    :class:`~vienetts_app.core.synthesis_context.SynthesisContext` and keeps
    that reference for every segment of the job, so a job can never switch
    engines mid-flight and a profile switch can never change audio that is
    already being generated. ``QwenEngineProvider`` in ``core.qwen_engine``
    implements this contract over the isolated model host.

    ``infer_stream`` yields 48 kHz mono float32 chunks. ``context`` is the
    job's engine identity; it may be ``None`` for legacy requests that only the
    VieNeu path serves, in which case ``voice``/``temperature`` carry the
    request's own settings. ``job_id`` is the worker's job id — providers that
    can cancel in-engine use it as their cancel key.
    """

    @property
    def profile(self) -> EngineId: ...

    @property
    def is_initialized(self) -> bool: ...

    def initialize(self) -> None: ...

    def infer_stream(
        self,
        text: str,
        *,
        context: SynthesisContext | None = None,
        voice: str | None = None,
        temperature: float | None = None,
        job_id: str = "",
    ) -> Iterator[np.ndarray]: ...

    def cancel(self, job_id: str) -> bool: ...

    def voice_op(self, op: VoiceOp) -> dict[str, Any]:
        """Run one voice-management operation and return the terminal payload.

        The provider owns its profile's catalog: VieNeu keeps the SDK voice
        registry, Qwen Base enrolls/removes clones in the app's clone store.
        A profile that cannot clone (CustomVoice) rejects the operation with a
        capability reason instead of silently doing nothing.
        """
        ...

    def close(self) -> None: ...


class VieNeuProvider:
    """VieNeu-TTS (in-process ONNX/CUDA, Turbo or Nano) behind the provider seam.

    VieNeu streams SDK chunks directly and cannot be stopped mid-call, so
    ``cancel`` is a no-op: the worker's own per-job cancel event is checked at
    every chunk boundary and is what stops a VieNeu job.
    """

    profile: EngineId = VIENEU

    def __init__(self, engine: TTSEngine | Any, *, profile: EngineId | None = None) -> None:
        self._engine = engine
        if profile is not None:
            self.profile = profile

    @staticmethod
    def _context_phonemes(context: SynthesisContext | None) -> dict[str, str] | None:
        if context is None:
            return None
        pairs = context.generation.phoneme_dict
        return dict(pairs) if pairs else None

    @property
    def is_initialized(self) -> bool:
        return bool(getattr(self._engine, "is_initialized", False))

    def initialize(self) -> None:
        """Load the model without synthesizing.

        Duck-typed engines without ``initialize`` (test doubles, third-party
        wrappers) are skipped: the warmup is best-effort by design and the
        first real request surfaces any load error.
        """
        initialize = getattr(self._engine, "initialize", None)
        if callable(initialize):
            initialize()

    def warm_text_pipeline(self) -> None:
        """Warm the SDK text front end; skipped for engines without it."""
        warm = getattr(self._engine, "warm_text_pipeline", None)
        if callable(warm):
            warm()

    def infer_stream(
        self,
        text: str,
        *,
        context: SynthesisContext | None = None,
        voice: str | None = None,
        temperature: float | None = None,
        job_id: str = "",
    ) -> Iterator[np.ndarray]:
        phonemes = self._context_phonemes(context)
        if phonemes:
            yield from self._engine.infer_stream(
                text, voice=voice, temperature=temperature, phoneme_dict=phonemes
            )
            return
        yield from self._engine.infer_stream(text, voice=voice, temperature=temperature)

    def infer_stream_export(
        self,
        text: str,
        *,
        context: SynthesisContext | None = None,
        voice: str | None = None,
        temperature: float | None = None,
        job_id: str = "",
    ) -> Iterator[np.ndarray]:
        """``infer_stream`` for a job with no live listener (perf 7.2).

        The worker calls this only for export jobs, so the engine may use
        export-sized codec chunks (``TTSEngine(export_chunk_frames=...)``).
        """
        phonemes = self._context_phonemes(context)
        if phonemes:
            yield from self._engine.infer_stream(
                text,
                voice=voice,
                temperature=temperature,
                export=True,
                phoneme_dict=phonemes,
            )
            return
        yield from self._engine.infer_stream(
            text, voice=voice, temperature=temperature, export=True
        )

    def infer_stream_segments(
        self,
        texts: Sequence[str],
        *,
        context: SynthesisContext | None = None,
        voice: str | None = None,
        temperature: float | None = None,
        job_id: str = "",
    ) -> Iterator[tuple[int, np.ndarray]]:
        """An export job's segments as ``(segment index, audio)`` (perf 7.3).

        The worker calls this only for multi-segment export jobs. The engine
        decides whether to batch (PyTorch + ``export_batch_size``); engines
        without the seam stream each segment on its export stream.
        """
        phonemes = self._context_phonemes(context)
        batched = getattr(self._engine, "infer_export_segments", None)
        if callable(batched):
            if phonemes:
                yield from batched(
                    texts, voice=voice, temperature=temperature, phoneme_dict=phonemes
                )
            else:
                yield from batched(texts, voice=voice, temperature=temperature)
            return
        for index, text in enumerate(texts):
            for chunk in self.infer_stream_export(
                text, context=context, voice=voice, temperature=temperature
            ):
                yield index, chunk

    def cancel(self, job_id: str) -> bool:
        return False

    def voice_op(self, op: VoiceOp) -> dict[str, Any]:
        """VieNeu's SDK voice registry (FR-3.4), persisted after every change.

        ``persist_voices`` redirects the SDK's site-packages default into app
        data; engines without it (test doubles) simply keep the in-memory
        registry, exactly like ``initialize``/``close`` above.
        """
        engine = self._engine
        if engine is None:
            raise TTSEngineError(
                "this worker has no VieNeu-TTS engine — voice management on the "
                "VieNeu profile needs the in-process engine"
            )
        if op.op == "add":
            engine.add_voice(op.name, op.clip_path, denoise=op.denoise, save=False)
            self._persist_voices(engine)
            return {"op": "add", "name": op.name}
        if op.op == "remove":
            engine.remove_voice(op.name, save=False)
            self._persist_voices(engine)
            return {"op": "remove", "name": op.name}
        audio, sample_rate = engine.denoise(op.clip_path)
        return {"op": "denoise", "audio": audio, "sample_rate": sample_rate}

    @staticmethod
    def _persist_voices(engine: Any) -> None:
        persist = getattr(engine, "persist_voices", None)
        if callable(persist):
            persist()

    def close(self) -> None:
        close = getattr(self._engine, "close", None)
        if callable(close):
            close()


@dataclass(frozen=True)
class EngineProviders:
    """Immutable per-profile provider selection for one worker.

    ``by_profile`` maps an engine profile to the provider that serves it.
    ``default`` serves jobs that carry no engine context (legacy requests) and
    is the prewarm target, i.e. the profile the app currently has active.
    Switching profiles means building a new set — never mutating a live one —
    which is what keeps a running job on its own engine.
    """

    by_profile: Mapping[EngineId, EngineProvider] = field(default_factory=dict)
    default: EngineProvider | None = None

    def __post_init__(self) -> None:
        frozen: dict[EngineId, EngineProvider] = {}
        for profile, provider in dict(self.by_profile).items():
            try:
                get_capabilities(profile)
            except EngineProfileError as exc:
                raise EngineProviderError(str(exc)) from exc
            _check_provider(provider, expected_profile=profile)
            frozen[profile] = provider
        object.__setattr__(self, "by_profile", MappingProxyType(frozen))
        if self.default is not None:
            _check_provider(self.default)

    @classmethod
    def for_engine(cls, engine: TTSEngine | Any) -> EngineProviders:
        """The single-engine (VieNeu) set: one provider serves every job."""
        provider = VieNeuProvider(engine)
        return cls(by_profile={VIENEU: provider}, default=provider)

    def provider_for_profile(self, profile: EngineId | None) -> EngineProvider:
        """The provider that owns ``profile``; ``None`` = the default engine.

        Voice operations route through here (their job carries a profile, not a
        synthesis context); synthesis uses :meth:`provider_for`.
        """
        if profile is None:
            if self.default is None:
                raise EngineProviderError(
                    "this worker has no default engine — submit the job with an engine "
                    "profile or context"
                )
            return self.default
        provider = self.by_profile.get(profile)
        if provider is None:
            available = ", ".join(sorted(self.by_profile)) or "none"
            raise EngineProviderError(
                f"engine profile {profile!r} is not available in this worker — "
                f"available: {available}"
            )
        return provider

    def provider_for(self, context: SynthesisContext | None) -> EngineProvider:
        """The provider that owns ``context``, resolved once per job.

        A context that names an engine is served only by a provider that
        serves the same engine: a GGUF-stamped context that somehow bypassed
        the submission gate can never be silently served by the PyTorch
        provider, nor the reverse.
        """
        provider = self.provider_for_profile(None if context is None else context.profile)
        engine = "" if context is None else str(getattr(context, "engine", "") or "")
        if engine and getattr(provider, "engine", "pytorch") != engine:
            raise EngineProviderError(f"engine {engine!r} is not available in this worker")
        return provider


def _check_provider(provider: object, *, expected_profile: EngineId | None = None) -> None:
    """Fail fast on a provider that cannot serve a job (not a protocol shape)."""
    for name in ("infer_stream", "initialize", "cancel", "voice_op", "close"):
        if not callable(getattr(provider, name, None)):
            raise EngineProviderError(
                f"engine provider {type(provider).__name__} must implement {name}()"
            )
    profile = getattr(provider, "profile", None)
    if not isinstance(profile, str) or not profile:
        raise EngineProviderError(
            f"engine provider {type(provider).__name__} must declare its engine profile"
        )
    if expected_profile is not None and profile != expected_profile:
        raise EngineProviderError(
            f"engine provider {type(provider).__name__} serves {profile!r}, "
            f"not {expected_profile!r}"
        )
