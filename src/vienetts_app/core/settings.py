"""Settings persistence: JSON in the platform data dir (§9).

The data dir is injectable so tests never touch the real user profile.
Corrupt, invalid, or unknown-content files degrade to defaults with a logged
warning — the app must never crash over a settings file.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import threading
import time
import uuid
from dataclasses import asdict
from pathlib import Path

import platformdirs

from vienetts_app.core.models import Settings, sanitize_phoneme_dict, sanitize_recent_voices

logger = logging.getLogger(__name__)

SETTINGS_FILENAME = "settings.json"
APP_NAME = "VieNeuTTSApp"

_MIGRATION_LOCK = threading.Lock()
_MIGRATED_TARGETS: set[Path] = set()
_LOAD_RETRY_ATTEMPTS = 5
_LOAD_RETRY_DELAY = 0.05


def _atomic_copy_file(source: Path, target: Path) -> None:
    temp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        shutil.copy2(source, temp)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                temp.chmod(0o600)
        os.replace(temp, target)
    except Exception:
        with contextlib.suppress(OSError):
            temp.unlink(missing_ok=True)
        raise


def _atomic_copy_tree(source: Path, target: Path) -> None:
    temp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        shutil.copytree(source, temp)
        os.replace(temp, target)
    except Exception:
        shutil.rmtree(temp, ignore_errors=True)
        raise


def _migrate_legacy_data_dir(target: Path) -> None:
    try:
        legacy = Path(platformdirs.user_data_dir(APP_NAME))
        if legacy == target or not legacy.is_dir():
            return
        target.mkdir(parents=True, exist_ok=True)
        legacy_settings = legacy / SETTINGS_FILENAME
        target_settings = target / SETTINGS_FILENAME
        if legacy_settings.is_file() and not target_settings.is_file():
            _atomic_copy_file(legacy_settings, target_settings)
        legacy_voices = legacy / "voices"
        target_voices = target / "voices"
        if legacy_voices.is_dir() and not target_voices.exists():
            _atomic_copy_tree(legacy_voices, target_voices)
        legacy_models = legacy / "models" / "official-v1"
        target_models = target / "models" / "official-v1"
        if (legacy_models / "install.json").is_file() and not target_models.exists():
            target_models.parent.mkdir(parents=True, exist_ok=True)
            _atomic_copy_tree(legacy_models, target_models)
    except Exception as exc:  # pragma: no cover
        logger.debug("Legacy data dir migration skipped: %s", exc)


def default_data_dir() -> Path:
    target = Path(platformdirs.user_data_dir(APP_NAME, appauthor=False))
    _ensure_legacy_migration(target)
    return target


def _ensure_legacy_migration(target: Path) -> None:
    """Run the legacy data-dir migration lazily, once per target dir.

    ``default_data_dir()`` is on every path — settings load/save, the crash
    log, the single-instance lock — and the copy-tree walk must not repeat
    on each call. Serialized under ``_MIGRATION_LOCK`` so concurrent callers
    wait for migration to finish instead of racing on a half-copied profile.
    """
    with _MIGRATION_LOCK:
        if target in _MIGRATED_TARGETS:
            return
        try:
            _migrate_legacy_data_dir(target)
        finally:
            _MIGRATED_TARGETS.add(target)


def _settings_path(data_dir: Path) -> Path:
    return data_dir / SETTINGS_FILENAME


def _clamp_engine_fields(data: dict) -> dict:
    """Drop a stale engine profile / Qwen device / language instead of failing.

    A profile id that this build does not know (renamed, or written by a newer
    build) must not nuke every other setting: ``Settings(**data)`` would raise
    and ``load_settings`` would fall back to all defaults, losing voices, model
    locations and export preferences. Only the offending field is dropped; the
    rest of the file loads normally. The synthesis language is profile-scoped,
    so it is clamped against the profile that survives this pass.
    """
    from vienetts_app.core.engine_profiles import (
        get_capabilities,  # noqa: PLC0415 - cheap, avoids cycle
        list_profiles,  # noqa: PLC0415 - cheap, avoids cycle
    )

    clamped = dict(data)
    if "m4b_bitrate" in clamped and clamped["m4b_bitrate"] not in ("64k", "96k", "128k"):
        logger.warning(
            "Ignoring invalid m4b_bitrate %r; falling back to 96k",
            clamped.pop("m4b_bitrate"),
        )
    profile = clamped.get("engine_profile")
    if profile is not None and profile not in list_profiles():
        logger.warning("Ignoring unknown engine_profile %r; falling back to VieNeu", profile)
        clamped.pop("engine_profile")
        profile = None
    device = clamped.get("qwen_device")
    if device is not None and device not in ("auto", "cpu", "cuda", "mps"):
        logger.warning("Ignoring unknown qwen_device %r; falling back to auto", device)
        clamped.pop("qwen_device")
    # Each variant field clamps independently so a corrupt value never
    # discards the inactive engine's preserved preferences (or vice versa).
    fmt = clamped.get("qwen_model_format")
    if fmt is not None and fmt not in ("official", "gguf"):
        logger.warning("Ignoring unknown qwen_model_format %r; falling back to gguf", fmt)
        clamped.pop("qwen_model_format")
    quant = clamped.get("qwen_gguf_quantization")
    if quant is not None and quant not in ("Q8_0", "Q4_K_M"):
        logger.warning("Ignoring unknown qwen_gguf_quantization %r; falling back to Q8_0", quant)
        clamped.pop("qwen_gguf_quantization")
    gguf_device = clamped.get("qwen_gguf_device")
    if gguf_device is not None and gguf_device not in ("auto", "cpu", "cuda", "metal"):
        logger.warning("Ignoring unknown qwen_gguf_device %r; falling back to auto", gguf_device)
        clamped.pop("qwen_gguf_device")
    language = clamped.get("synthesis_language")
    if language is not None:
        active = profile if profile is not None else "vieneu"
        supported = {option.code for option in get_capabilities(active).languages}
        if language != "" and language not in supported:
            logger.warning(
                "Ignoring synthesis_language %r (not supported by %s); using the profile default",
                language,
                active,
            )
            clamped.pop("synthesis_language")
    asr_backend = clamped.get("asr_backend")
    if asr_backend is not None and asr_backend not in (
        "auto",
        "faster_whisper",
        "whisper_cpp",
        "openai_api",
    ):
        logger.warning("Ignoring unknown asr_backend %r; falling back to auto", asr_backend)
        clamped.pop("asr_backend")
    asr_device = clamped.get("asr_device")
    if asr_device is not None and asr_device not in (
        "auto",
        "cpu",
        "cuda",
        "metal",
    ):
        logger.warning("Ignoring unknown asr_device %r; falling back to auto", asr_device)
        clamped.pop("asr_device")
    asr_threads = clamped.get("asr_threads")
    if asr_threads is not None and (
        isinstance(asr_threads, bool)
        or not isinstance(asr_threads, int)
        or not (0 <= asr_threads <= 64)
    ):
        logger.warning("Ignoring invalid asr_threads %r; falling back to 0", asr_threads)
        clamped.pop("asr_threads")
    diar_backend = clamped.get("diarization_backend")
    if diar_backend == "nemo":
        # The removed backend never worked (the frozen runtime cannot import
        # NeMo); keep the file usable by upgrading it to the native backend.
        logger.warning("Migrating removed diarization_backend 'nemo' to nemotron_gguf")
        clamped["diarization_backend"] = "nemotron_gguf"
        diar_backend = "nemotron_gguf"
    if diar_backend is not None and diar_backend not in (
        "auto",
        "nemotron_gguf",
        "acoustic",
    ):
        logger.warning(
            "Ignoring unknown diarization_backend %r; falling back to auto", diar_backend
        )
        clamped.pop("diarization_backend")
    diar_device = clamped.get("diarization_device")
    if diar_device is not None and diar_device not in (
        "auto",
        "cpu",
        "vulkan",
        "metal",
        "cuda",
    ):
        logger.warning("Ignoring unknown diarization_device %r; falling back to auto", diar_device)
        clamped.pop("diarization_device")
    diar_threads = clamped.get("diarization_threads")
    if diar_threads is not None and (
        isinstance(diar_threads, bool)
        or not isinstance(diar_threads, int)
        or not (0 <= diar_threads <= 64)
    ):
        logger.warning("Ignoring invalid diarization_threads %r; falling back to 0", diar_threads)
        clamped.pop("diarization_threads")
    export_speakers = clamped.get("subtitle_export_speaker_labels")
    if export_speakers is not None and not isinstance(export_speakers, bool):
        logger.warning(
            "Ignoring invalid subtitle_export_speaker_labels %r; falling back to false",
            export_speakers,
        )
        clamped.pop("subtitle_export_speaker_labels")
    if "asr_cloud_fallback" in clamped and not isinstance(clamped["asr_cloud_fallback"], bool):
        # bool only: a stray 1/"yes"/null must not opt the user into uploads.
        logger.warning(
            "Ignoring invalid asr_cloud_fallback %r; falling back to false",
            clamped.pop("asr_cloud_fallback"),
        )
    max_spk = clamped.get("diarization_max_speakers")
    if max_spk is not None and (
        isinstance(max_spk, bool) or not isinstance(max_spk, int) or not (0 <= max_spk <= 16)
    ):
        logger.warning("Ignoring invalid diarization_max_speakers %r; falling back to 0", max_spk)
        clamped.pop("diarization_max_speakers")
    for field, low, high in (
        ("llm_concurrency", 0, 8),
        ("llm_timeout_s", 15, 600),
        ("llm_batch_size", 5, 60),
    ):
        if field in clamped:
            value = clamped[field]
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                logger.warning("Ignoring invalid %s; using default", field)
                clamped.pop(field)
    for str_field in (
        "asr_model",
        "asr_language",
        "asr_api_base_url",
        "asr_api_key",
        "asr_api_model",
        "diarization_model",
        "llm_base_url",
        "llm_api_key",
        "llm_model",
        "llm_model_refine",
        "llm_model_translate",
        "llm_model_fit",
    ):
        if str_field in clamped and not isinstance(clamped[str_field], str):
            clamped.pop(str_field)
    return clamped


def _clamp_recent_voices(data: dict) -> dict:
    """Clean ``recent_voices`` in place of failing the whole file over it.

    Recents are a convenience: a malformed value (wrong type, unknown profile,
    non-string ids, too many entries) loses only what is unusable.
    """
    if "recent_voices" not in data:
        return data
    raw = data["recent_voices"]
    cleaned = sanitize_recent_voices(raw)
    expected = {key: list(ids) for key, ids in cleaned.items()}
    if raw != expected:
        logger.warning("Cleaning invalid recent_voices %r -> %r", raw, expected)
    return {**data, "recent_voices": cleaned}


def _clamp_phoneme_dict(data: dict) -> dict:
    """Clean ``phoneme_dict`` in place of failing the whole settings file."""
    if "phoneme_dict" not in data:
        return data
    raw = data["phoneme_dict"]
    cleaned = sanitize_phoneme_dict(raw)
    if raw != cleaned:
        logger.warning("Cleaning invalid phoneme_dict entries")
    return {**data, "phoneme_dict": cleaned}


def _read_settings_text(path: Path) -> str:
    """Read ``path`` with bounded retries for transient Windows sharing locks."""
    for attempt in range(_LOAD_RETRY_ATTEMPTS):
        try:
            return path.read_text(encoding="utf-8")
        except PermissionError:
            if attempt + 1 == _LOAD_RETRY_ATTEMPTS:
                raise
            time.sleep(_LOAD_RETRY_DELAY)
    raise AssertionError("unreachable")  # pragma: no cover


def load_settings(data_dir: Path | None = None) -> Settings:
    """Load settings from ``data_dir`` (default: platform data dir).

    Missing file or directory → defaults. Corrupt JSON, non-dict JSON, unknown
    fields, unreadable/locked files, or values that fail validation → defaults
    + logged warning, except for the engine fields and ``recent_voices``, which
    are clamped individually so a stale profile id or a garbled recents list
    never discards the rest of the file.
    """
    path = _settings_path(default_data_dir() if data_dir is None else Path(data_dir))
    try:
        if not path.is_file():
            return Settings()
        if os.name != "nt":
            with contextlib.suppress(OSError):
                path.chmod(0o600)
        raw_text = _read_settings_text(path)
        data = json.loads(raw_text)
        if not isinstance(data, dict):
            raise TypeError(f"expected a JSON object, got {type(data).__name__}")
        return Settings(**_clamp_phoneme_dict(_clamp_recent_voices(_clamp_engine_fields(data))))
    except OSError as exc:
        logger.warning("Could not read settings file %s (%s); using defaults", path, exc)
        return Settings()
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        logger.warning("Ignoring invalid settings file %s (%s); using defaults", path, exc)
        return Settings()


def save_settings(settings: Settings, data_dir: Path | None = None) -> Path:
    """Write ``settings`` as JSON into ``data_dir`` (created if needed).

    Atomic (temp file + ``os.replace``, same pattern as the audiobook
    workspace): a crash mid-write can never truncate the live file and wipe
    every setting back to defaults.
    """
    path = _settings_path(default_data_dir() if data_dir is None else Path(data_dir))
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(asdict(settings), indent=2)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        if os.name == "nt":
            temp.write_text(payload, encoding="utf-8")
        else:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                output.write(payload)
        # Antivirus / OneDrive can hold the destination beyond a sub-second
        # retry window on Windows — budget ~1.2s before failing.
        for attempt in range(8):
            try:
                os.replace(temp, path)
                break
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.15)
    except OSError:
        # Best-effort cleanup of the orphaned temp file; the failure itself
        # propagates (callers surface it as errorText).
        with contextlib.suppress(OSError):
            temp.unlink(missing_ok=True)
        raise
    return path
