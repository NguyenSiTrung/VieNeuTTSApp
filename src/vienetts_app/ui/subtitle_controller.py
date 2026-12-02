"""SubtitleController: QML-facing SRT dub/transcript studio.

Registered by app.py as the QML context property ``subtitleController``. Owns the
subtitle workspace (:mod:`core.subtitle_project`) and reuses the app's engine
through AppController's synthesis-listener seam — one worker, one model, no
second load — exactly like AudiobookController and BatchFileController.

How a render works
------------------
The parsed cues are grouped into *speech units* (:func:`core.align.speech_units`):
one unit per cue, or whole sentences when ``mergeSentences`` is on. Units are
synthesized sequentially through the listener seam; each finished unit's WAV is
read back, split across its cues when merged, planned forward and streamed into
``track.wav`` by :class:`core.subtitle_project.SubtitleTrackRenderer`. Nothing
holds the whole track in RAM, so a two-hour film is fine.

Two fit policies (see :mod:`core.align`):

``dub``         SRT clock is master — compress an overlong take up to
                ``rateCap``, push later cues on overflow. Export the WAV and
                the retimed SRT to mux back onto the video.
``transcript``  voice is master — never compress, reproduce the subtitle's
                pauses capped at ``maxGapMs``. Cue times drift later; synced
                playback highlights from the *measured* timeline, so the
                highlight stays correct.

Changing any policy knob changes the render fingerprint, so the next ``render``
re-renders; an unchanged fingerprint reuses the cached ``track.wav``
(NFR-A1: never re-synthesize what is cached).

QML surface (context property ``subtitleController``):
    loaded bool                    title / sourcePath str
    cueCount int                   cues QVariantList [{index,startMs,endMs,
                                   startLabel,endLabel,text}]
    activeCue int (-1 = none)      activeCharStart / activeCharEnd int
    mode "dub"|"transcript" (rw)   rateCap float (rw)
    maxGapMs int (rw)              offsetMs int (rw)
    mergeSentences bool (rw)       voice str (rw; "" → app defaultVoice)
    policySummary QVariantMap
    rendering bool                 renderProgress float 0..1
    rendered bool                  durationMs int
    statsSummary str
    playerState "stopped"|"playing"|"paused"
    positionMs int
    exporting bool
    errorText str
    importSrt(path)->bool   render()   cancelRender()   clear()
    play() pause() resume() stopPlay() seek(ms) seekToCue(index)
    exportTrack(dir)->str   exportSrt(dir)->str   shutdown()

Controller error copy is Vietnamese (UI language); engine/store passthrough
messages surface verbatim.
"""

from __future__ import annotations

import bisect
import contextlib
import datetime as _dt
import hashlib
import json
import logging
import os
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

from PySide6.QtCore import (
    Property,
    QCoreApplication,
    QObject,
    QTimer,
    QUrl,
    Signal,
    Slot,
)

from vienetts_app.core.align import (
    MODE_DUB,
    MODE_TRANSCRIPT,
    MODES,
    FitPolicy,
    clamp_rate_cap,
    policy_summary,
    speech_units,
    split_unit_audio,
)
from vienetts_app.core.artifacts import SynthesisArtifact
from vienetts_app.core.asr import (
    AsrCancelled,
    AsrConfig,
    default_asr_threads,
    release_asr_models,
    release_idle_asr_models,
)
from vienetts_app.core.audio import DEFAULT_SAMPLE_RATE, export_audio_file, read_wav
from vienetts_app.core.diarization import (
    DiarizationCancelled,
    DiarizationConfig,
    diarize_cues,
    extract_speaker_reference_wav,
    refine_cues_speech_bounds,
    remap_speakers_to_previous,
    select_speaker_reference_clip,
)
from vienetts_app.core.engine import VOICES_FILENAME
from vienetts_app.core.llm_refine import LlmConfig, max_chars_for_window, refine_cues_with_llm
from vienetts_app.core.paths import normalize_local_path, sanitize_filename
from vienetts_app.core.processes import terminate_children
from vienetts_app.core.subtitle_project import (
    SubtitleProject,
    SubtitleProjectError,
    SubtitleProjectStore,
    SubtitleTrackRenderer,
    UnitClipCache,
    _replace_retrying,
    build_project,
    export_srt_file,
    fingerprint_matches_inputs,
    render_fingerprint,
)
from vienetts_app.core.subtitles import (
    Cue,
    SubtitleError,
    clean_cue_text,
    cues_text,
    format_timestamp,
    read_cues,
)
from vienetts_app.core.synthesis_context import SynthesisContext
from vienetts_app.core.timeline import (
    Timeline,
    active_word,
    locate_segment,
    word_spans,
)
from vienetts_app.core.transcribe_pipeline import (
    ACOUSTIC_FALLBACK_NOTE,
    ASR_TEXT,
    DIAR_CANCELLED_NOTE,
    DIAR_FAILED_NOTE,
    DIAR_TEXT,
    NEMOTRON_UNAVAILABLE_NOTE,
    run_transcription,
)
from vienetts_app.core.video_dub import (
    VideoDubCancelled,
    build_duck_spans,
    dub_overrun_ms,
    find_companion_srt,
    find_companion_video,
    is_video_path,
    mux_dubbed_video,
    supports_soft_subtitles,
)
from vienetts_app.ui.bg_ops import (
    OrderedExecutor,
    ProgressRelay,
    SyncOrderedExecutor,
    run_on_thread_pool,
)
from vienetts_app.ui.list_models import DictListModel
from vienetts_app.ui.playback import PlaybackController

logger = logging.getLogger(__name__)


# Controller properties with no QML binding. They are public Python surface for
# hosts and integrations (Studio bridges, tests), not dead code: the unit test
# ``test_every_property_is_consumed_or_api_only`` asserts this list stays exact.
#  - state: the canonical derived state machine (QML gates on the mutually
#    exclusive primitives that derive it; busyOwner is read by the dock).
#  - title / sourcePath / cueCount / cues / policySummary: project
#    metadata for hosts (Studio opens a project by id, not by parsing QML).
#  - activeCharStart / activeCharEnd: word-level transport position API used by
#    Python consumers; the card and video preview read activeCue, positionMs,
#    and durationMs.
#  - invalidationReason / exportBlockedReason: machine-readable companions to
#    the human-readable invalidationMessage and export gating.
API_ONLY_PROPERTIES: Final[frozenset[str]] = frozenset(
    {
        "activeCharEnd",
        "activeCharStart",
        "cueCount",
        "cues",
        "exportBlockedReason",
        "invalidationReason",
        "policySummary",
        "sourcePath",
        "state",
        "title",
    }
)


#: Concurrent ASR + Nemotron (FR-4.2) stays off until the bench gate measures
#: a win on a host with real runtimes (unmeasured: bead VieNeuTTSApp-4p0t).
_TRANSCRIBE_PARALLEL: Final = False

#: How often an idle Whisper model is offered for release (FR-3.7); the model
#: itself goes after ``asr.FASTER_WHISPER_IDLE_S`` without a run.
_ASR_IDLE_TICK_MS: Final = 60_000


@lru_cache(maxsize=1)
def _auto_asr_threads() -> int:
    """The host's automatic ASR thread count, probed (sysctl) once per process."""
    return default_asr_threads()


def _localize_note(note: str, translated: dict[str, str]) -> str:
    """``note`` in the UI language when it matches a template in ``translated``.

    Templates may end in ``{error}``; the error text after the fixed part is
    carried over into the translation.
    """
    for source, target in translated.items():
        head, marker, _ = source.partition("{error}")
        if note == source:
            return target
        if marker and note.startswith(head):
            return target.replace("{error}", note[len(head) :])
    return note


#: FR-6.3: ``subtitles/_media_cache`` (one entry per video: ``source_16k.wav``,
#: its sidecar, the ASR and diarization caches) is capped at 5 GiB, and an
#: entry unused for 30 days goes. "Used" is its sidecar's mtime, bumped
#: whenever the controller reads the entry (transcription, speech bounds).
MEDIA_CACHE_CAP_BYTES: Final = 5 * 1024**3
MEDIA_CACHE_MAX_AGE_S: Final = 30 * 24 * 60 * 60
_MEDIA_CACHE_DIRNAME: Final = "_media_cache"
_SOURCE_16K: Final = "source_16k.wav"
_SOURCE_16K_SIDECAR: Final = _SOURCE_16K + ".json"


def _mark_media_used(cache_dir: Path) -> None:
    """Bump ``cache_dir``'s last-use stamp (its sidecar's mtime); worker thread."""
    with contextlib.suppress(OSError):
        os.utime(cache_dir / _SOURCE_16K_SIDECAR)


def _media_entry_usage(entry: Path) -> tuple[float, int]:
    """``(last use, bytes)`` of one media-cache entry.

    The last use is the sidecar's mtime; an entry without one (older caches,
    an interrupted conversion) falls back to its newest file.
    """
    size = 0
    newest = 0.0
    for folder, _dirs, files in os.walk(entry):
        for name in files:
            with contextlib.suppress(OSError):
                stat = os.stat(os.path.join(folder, name))
                size += stat.st_size
                newest = max(newest, stat.st_mtime)
    try:
        last_use = (entry / _SOURCE_16K_SIDECAR).stat().st_mtime
    except OSError:
        last_use = newest
        if not last_use:
            with contextlib.suppress(OSError):
                last_use = entry.stat().st_mtime
    return last_use, size


def evict_media_cache(
    root: Path,
    *,
    keep: Collection[Path] = (),
    cap_bytes: int = MEDIA_CACHE_CAP_BYTES,
    max_age_s: float = MEDIA_CACHE_MAX_AGE_S,
    now: float | None = None,
) -> list[Path]:
    """Evict media-cache entries under ``root``; returns the removed dirs.

    Worker thread only (it walks every entry). Entries unused for
    ``max_age_s`` go first; then the least recently used go until the whole
    cache — ``keep`` included — fits ``cap_bytes``. Nothing in ``keep`` (the
    active project's entry) is ever removed.
    """
    try:
        children = [child for child in Path(root).iterdir() if child.is_dir()]
    except OSError:
        return []
    clock = time.time() if now is None else float(now)
    usage = [(child, *_media_entry_usage(child)) for child in children]
    total = sum(size for _child, _used, size in usage)
    kept = {Path(path) for path in keep}
    removed: list[Path] = []
    for child, last_use, size in sorted(usage, key=lambda item: item[1]):
        if child in kept:
            continue
        if clock - last_use <= max_age_s and total <= cap_bytes:
            continue
        shutil.rmtree(child, ignore_errors=True)
        if child.exists():
            continue  # held open (Windows): the next sweep retries it
        removed.append(child)
        total -= size
    return removed


class _CueLookup:
    """First cue (in list order) spanning a time, by bisect (FR-6.2).

    Cues are indexed by start; ``_reach[k]`` is the latest end among the
    first ``k + 1`` starts, so a lookup walks back from the bisect point only
    while an earlier cue can still span the time — one step for ordinary
    non-overlapping subtitles. Overlapping and unsorted cues answer exactly
    like the linear first-match scan this replaces.
    """

    __slots__ = ("_ends", "_order", "_reach", "_starts")

    def __init__(self, cues: Sequence[Cue]) -> None:
        order = sorted(range(len(cues)), key=lambda i: (cues[i].start_ms, i))
        self._order = order
        self._starts = [cues[i].start_ms for i in order]
        self._ends = [cues[i].end_ms for i in order]
        reach: list[int] = []
        latest = 0
        for end in self._ends:
            latest = max(latest, end)
            reach.append(latest)
        self._reach = reach

    def index_at(self, ms: int) -> int:
        pos = bisect.bisect_right(self._starts, ms) - 1
        found = -1
        while pos >= 0 and self._reach[pos] > ms:
            if self._ends[pos] > ms and (found < 0 or self._order[pos] < found):
                found = self._order[pos]
            pos -= 1
        return found


#: A project.json's identity for the picker cache: (mtime, size, inode) of
#: project.json and of the render stamp the "rendered" flag is checked against.
_ProjectStamp = tuple[int, ...]


def _file_stamp(path: Path) -> tuple[int, ...]:
    try:
        stat = path.stat()
    except OSError:
        return ()
    return (stat.st_mtime_ns, stat.st_size, stat.st_ino)


def _scan_project_rows(
    store: SubtitleProjectStore,
    known: dict[str, tuple[_ProjectStamp, dict[str, Any] | None]],
) -> tuple[list[dict[str, Any]], dict[str, tuple[_ProjectStamp, dict[str, Any] | None]]]:
    """The picker rows, newest first, parsing only project.json files whose
    stat changed since ``known`` (FR-6.1). Worker thread only."""
    try:
        children = sorted(child for child in store.root.iterdir() if child.is_dir())
    except OSError:
        return [], {}
    rows: list[dict[str, Any]] = []
    stamps: dict[str, tuple[_ProjectStamp, dict[str, Any] | None]] = {}
    for child in children:
        pid = child.name
        stamp = _file_stamp(store.project_path(pid))
        if not stamp:
            continue
        stamp += (-1, *_file_stamp(store.render_stamp_path(pid)))
        hit = known.get(pid)
        row = hit[1] if hit is not None and hit[0] == stamp else _project_row(store, pid, stamp[0])
        stamps[pid] = (stamp, row)  # an unreadable file is not parsed again either
        if row is not None:
            rows.append(row)
    rows.sort(key=lambda row: str(row["createdAt"]), reverse=True)
    return rows, stamps


def _project_row(store: SubtitleProjectStore, pid: str, mtime_ns: int) -> dict[str, Any] | None:
    project = store.load(pid)
    if project is None:
        return None
    # FR-5.7: a commit cut off between project.json and the track promote
    # left another render's track.wav — the row is unrendered, as openProject.
    rendered = (
        project.rendered
        and project.render_id == store.track_render_id(pid)
        and fingerprint_matches_inputs(project)
    )
    modified_at = (
        _dt.datetime.fromtimestamp(mtime_ns / 1e9).astimezone().isoformat(timespec="seconds")
    )
    return {
        "id": project.id,
        "title": project.title,
        "cueCount": project.cue_count,
        "durationMs": project.total_ms if rendered else 0,
        "rendered": rendered,
        "hasVideo": bool(project.video_path),
        "createdAt": project.created_at,
        "modifiedAt": modified_at,
    }


def _default_player_factory() -> PlaybackController:
    return PlaybackController()


def _default_store_factory(data_dir: Path) -> SubtitleProjectStore:
    return SubtitleProjectStore(Path(data_dir) / "subtitles")


def _speaker_ref_key_path(ref_wav: Path) -> Path:
    """Sidecar of ``ref_<speaker>.wav``: the key it was extracted under."""
    return ref_wav.with_suffix(".key")


def _speaker_ref_is_current(ref_wav: Path, key: str) -> bool:
    """True when the cached reference clip was extracted under ``key`` (FR-1.3).

    A clip with no sidecar (an older release, or an interrupted extraction)
    is stale and gets re-extracted once.
    """
    if not key:
        return False
    try:
        return (
            ref_wav.stat().st_size > 0
            and _speaker_ref_key_path(ref_wav).read_text(encoding="utf-8") == key
        )
    except OSError:
        return False


@lru_cache(maxsize=2)
def _voice_entry_digests(path: str, mtime_ns: int, size: int) -> dict[str, str]:
    """name → digest of its ``voices.json`` entry, parsed once per file version."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    presets = data.get("presets") if isinstance(data, dict) else None
    if not isinstance(presets, dict):
        return {}
    return {
        str(name): hashlib.sha256(
            json.dumps(entry, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        for name, entry in presets.items()
        if isinstance(entry, dict)
    }


def _voice_stamp(voices_file: Path, voice: str) -> str:
    """Digest of ``voice``'s saved entry in ``voices.json``; ``""`` without one.

    Part of a unit clip cache key (FR-5.1): a VieNeu voice re-enrolled under
    the same name gets new reference codes, which must not reuse the clips
    the old ones produced. (A Qwen clone's context carries a fresh clone id.)
    """
    try:
        stat = voices_file.stat()
    except OSError:
        return ""
    return _voice_entry_digests(str(voices_file), stat.st_mtime_ns, stat.st_size).get(voice, "")


@dataclass(frozen=True)
class _UnitRequest:
    """What one speech unit is synthesized from; ``key`` names its cached clip
    (``""`` when the engine identity is unknown: such audio is never reused)."""

    text: str
    voice: str
    context: SynthesisContext | None
    key: str


# Keys of one `cues` row — the roles of `cueModel`.
# Note: `"index"` is intentionally omitted from roleNames() because QtQuick
# ListView reserves `index` for the 0-based delegate row index; `DictListModel`
# still keys diffs on `row["index"]` and `modelData.index` carries the 1-based
# SRT sequence number.
CUE_ROLES = (
    "startMs",
    "endMs",
    "startLabel",
    "endLabel",
    "text",
    "speaker",
    "voice",
    "fitRate",
    "overflowMs",
    "overBudget",
)

#: Transcript mode's real default: preserve pauses but cap them (FR-1.5).
TRANSCRIPT_DEFAULT_MAX_GAP_MS = 1500


@dataclass
class _PendingInvalidation:
    """A render-destroying change awaiting the user's confirmation (FR-1.1).

    The controller's own state is untouched while this is pending: a rejected
    change needs only the property's notify signal to snap the control back,
    and an accepted change runs ``apply`` exactly once.
    """

    reason: str
    message: str
    apply: Callable[[], None]
    revert_signals: tuple[Any, ...] = ()
    #: True for async AI ops whose ``done()`` marks staleness only on success.
    defer_stale: bool = False


#: Project fields that change no audio. A field setter writes only its own
#: field onto the stored project (FR-1.6), and a render's commit keeps the
#: value saved during the render.
_SETTING_FIELDS: Final[tuple[str, ...]] = (
    "title",
    "video_path",
    "video_mix_mode",
    "video_bg_gain_db",
    "embed_subtitles",
    "subtitle_embed_mode",
    "llm_glossary",
)


def _voiced_speakers(project: SubtitleProject) -> dict[str, str]:
    """The speaker voices ``project``'s audio depends on.

    Like the render fingerprint, this ignores speakers no cue uses and
    whitespace around names.
    """
    used = {cue.speaker.strip() for cue in project.cues if cue.speaker.strip()}
    return {
        str(key).strip(): str(voice).strip()
        for key, voice in project.speaker_voices.items()
        if str(key).strip() in used and str(voice).strip()
    }


def _merge_onto_render(
    render: SubtitleProject,
    base: SubtitleProject | None,
    latest: SubtitleProject | None,
) -> tuple[SubtitleProject, str]:
    """Merge a render's commit with what changed since that render began.

    ``render`` is the render's start snapshot plus its outputs. ``base`` is
    the project as the render began, and ``latest`` the project now. This is
    a three-way merge (FR-1.6). A setting changed since ``base`` keeps its new
    value on the render. An edit to what the render speaks — the cues, or the
    voice of a speaker a cue uses — keeps ``latest`` instead, without the
    render's outputs, which no longer match it. The second item names that
    edit (``"cue_edit"``/``"speaker_voice"``), or is ``""``.
    """
    if base is None or latest is None or latest.id != render.id:
        return render, ""
    edit = ""
    if latest.cues != base.cues:
        edit = "cue_edit"
    elif _voiced_speakers(latest) != _voiced_speakers(base):
        edit = "speaker_voice"
    if edit:
        outdated = replace(
            latest, total_ms=0, stats=None, adjusted=(), cue_rates=(), render_id=render.render_id
        )
        return outdated, edit
    changes = {
        name: getattr(latest, name)
        for name in _SETTING_FIELDS
        if getattr(latest, name) != getattr(base, name)
    }
    if latest.speaker_voices != base.speaker_voices:
        changes["speaker_voices"] = latest.speaker_voices  # unused speakers only
    return (replace(render, **changes) if changes else render), ""


class _RenderCommitStore:
    """The store as one render's :class:`SubtitleTrackRenderer` sees it.

    ``finish()`` saves the render's start snapshot plus its outputs. Saved as
    is, that commit overwrote whatever was stored during the render: a
    setting, an enrolled voice, or an edit another tab saved (FR-1.6). This
    view's ``save`` merges the commit onto the latest stored project instead
    (:func:`_merge_onto_render`), under the controller's store lock. The
    commit keeps its ``render_id``. Every other call reaches the real store.
    """

    def __init__(
        self, store: SubtitleProjectStore, base: SubtitleProject | None, lock: threading.Lock
    ) -> None:
        self._store = store
        self._base = base
        self._lock = lock
        #: The input edit that won over the commit (``""`` when none did).
        self.kept_edit = ""

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    def save(self, project: SubtitleProject) -> Path:
        with self._lock:
            latest = self._store.load(project.id)
            merged, self.kept_edit = _merge_onto_render(project, self._base, latest)
            return self._store.save(merged)


class SubtitleController(QObject):
    """SRT timeline studio exposed to QML; dependencies injectable."""

    loadedChanged = Signal()
    llmGlossaryChanged = Signal()
    titleChanged = Signal()
    sourcePathChanged = Signal()
    cuesChanged = Signal()
    activeCueChanged = Signal()
    activeSpanChanged = Signal()
    renderingChanged = Signal()
    renderProgressChanged = Signal()
    renderedChanged = Signal()
    durationChanged = Signal()
    statsChanged = Signal()
    playerStateChanged = Signal()
    positionMsChanged = Signal()
    modeChanged = Signal()
    rateCapChanged = Signal()
    maxGapMsChanged = Signal()
    offsetMsChanged = Signal()
    mergeSentencesChanged = Signal()
    voiceChanged = Signal()
    policyChanged = Signal()
    exportingChanged = Signal()
    errorTextChanged = Signal()
    hintTextChanged = Signal()
    noticeLevelChanged = Signal()
    exportFinished = Signal(str, str)  # path, error ("" = ok)
    #: Burn-in re-encodes and can take minutes; this carries ffmpeg's fraction
    #: so the card shows a real bar instead of a silent freeze.
    exportProgressChanged = Signal()
    overrunChanged = Signal()
    videoChanged = Signal()
    videoSeekRequested = Signal(int)
    videoReleaseRequested = Signal()
    speakersChanged = Signal()
    aiBusyChanged = Signal()
    aiProgressChanged = Signal()
    #: A render-destroying change is staged and needs a user decision.
    renderInvalidationRequested = Signal(str, str)
    pendingInvalidationChanged = Signal()
    staleChanged = Signal()
    projectsChanged = Signal()
    stateChanged = Signal()
    busyOwnerChanged = Signal()

    def __init__(
        self,
        app_controller: Any,
        *,
        data_dir: Path | None = None,
        player_factory: Callable[[], PlaybackController] | None = None,
        store_factory: Callable[[Path], SubtitleProjectStore] | None = None,
        bg_runner: Callable[..., None] | None = None,
        unit_executor: OrderedExecutor | SyncOrderedExecutor | None = None,
    ) -> None:
        super().__init__()
        from vienetts_app.core.settings import default_data_dir

        self._app = app_controller
        self._data_dir = default_data_dir() if data_dir is None else Path(data_dir)
        factory = _default_store_factory if store_factory is None else store_factory
        self._store = factory(self._data_dir)
        player_factory = _default_player_factory if player_factory is None else player_factory
        self._player = player_factory()
        self._run_bg = bg_runner if bg_runner is not None else run_on_thread_pool
        # FR-3.7: started by the first transcription (only it loads a Whisper
        # model); each tick offers an idle model for release on a worker.
        self._asr_idle_timer = QTimer(self)
        self._asr_idle_timer.setInterval(_ASR_IDLE_TICK_MS)
        self._asr_idle_timer.timeout.connect(self._release_idle_asr_models)
        # Dub units are read → split → time-stretched → written on ONE ordered
        # worker (perf_hardening FR-2.4): the track is written cue by cue, so
        # placement must apply in submission order, off the GUI thread. The
        # render generation drops queued work of a cancelled/replaced render.
        self._units_exec = OrderedExecutor(self) if unit_executor is None else unit_executor
        self._render_generation = 0

        self._project: SubtitleProject | None = None
        self._renderer: SubtitleTrackRenderer | None = None
        # FR-1.1: the render's start snapshot (the spec's `_render_cues`) and
        # its effective default voice. Units read only these, never
        # self._project, which an edit or AI delivery may replace mid-render.
        self._render_project: SubtitleProject | None = None
        self._render_voice = ""
        # FR-1.6: the running render's view of the store (its commit merges
        # onto the latest project.json). The lock serializes every
        # load-modify-save of project.json across the GUI thread and the
        # unit worker that commits a render.
        self._render_commit: _RenderCommitStore | None = None
        self._store_lock = threading.Lock()
        # FR-5.1: the running render's raw unit clip cache, the cache key of
        # the unit being synthesized, and its voices' voices.json stamps.
        self._render_cache: UnitClipCache | None = None
        self._unit_key = ""
        self._render_voice_stamps: dict[str, str] = {}
        # Engine-identity hashes of the running render, per context (7.2):
        # a fully cached render keys thousands of units with a few contexts.
        self._render_fingerprints: dict[SynthesisContext, str] = {}
        self._units: list[tuple[int, ...]] = []
        self._unit_index = 0
        self._job_id: str | None = None
        self._rendering = False
        self._render_progress = 0.0
        self._unit_progress = 0.0
        self._play_after_render = False
        self._error_text = ""
        self._notice_level = "error"
        # FR-3.6: non-fatal feedback for actions that used to return silently.
        self._hint_text = ""
        self._exporting = False
        self._export_progress = 0.0
        # FR-1.7: each export runs under its own generation. Cancel, clear()
        # and shutdown bump it, which stops that export's worker (its
        # cancel_check compares generations) and voids its callbacks.
        self._export_generation = 0
        # The generation that holds the `exporting` latch.
        self._latched_export = 0
        # Generation-checked relay for ffmpeg video export progress so late
        # ticks arriving after cancel/clear/completion are dropped cleanly.
        self._export_progress_relay = ProgressRelay(
            lambda: (
                self._export_generation
                if (self._exporting and self._latched_export == self._export_generation)
                else -1
            ),
            self._on_export_progress,
            self,
        )
        # Output paths of exports still in flight, so overlapping exports
        # never pick the same name.
        self._export_targets: set[Path] = set()

        self._mode = MODE_DUB
        self._rate_cap = 1.5
        self._max_gap_ms = 0
        #: True once the user set the gap explicitly; until then transcript
        #: mode uses its real default instead of "uncapped" (FR-1.5).
        self._max_gap_ms_set = False
        self._offset_ms = 0
        self._merge_sentences = False
        self._voice = ""
        self._pending_video_path = ""
        self._video_mix_mode = "duck"
        self._video_bg_gain_db = -16.0
        self._embed_subtitles = True
        self._subtitle_embed_mode = "soft"
        self._ai_busy = False
        self._ai_stage_text = ""
        self._ai_progress = 0.0
        self._ai_generation = 0
        self._ai_cancel_flag = False
        # FR-1.2: AI workers report stage/batch progress through this relay,
        # which paints it on the GUI thread; a report whose op was cancelled
        # or has finished (generation moved on, or no AI op busy) is dropped.
        self._ai_progress_relay = ProgressRelay(
            lambda: self._ai_generation if self._ai_busy else -1,
            self._on_ai_progress,
            self,
        )
        # FR-1.3: speaker auditions run on their own generation, so playing a
        # sample never drops an AI op's result (or the reverse). A newer
        # playback request supersedes a pending audition.
        self._sample_generation = 0
        # FR-1.1: the staged change (None when nothing awaits confirmation),
        # and confirmed changes queued while a render or AI op is running.
        self._pending_invalidation: _PendingInvalidation | None = None
        self._deferred_invalidations: list[_PendingInvalidation] = []
        # FR-1.2: why the on-disk render no longer matches the current inputs.
        self._stale_reason = ""
        self._last_stats: Any = None
        self._last_stats_project_id = ""
        # FR-1.6: cue edits not yet re-rendered (guards a re-ASR overwrite).
        self._cues_dirty = False

        # Reader / karaoke state (mirrors AudiobookController's sync reader).
        self._timeline: Timeline | None = None
        self._words: list[tuple[int, int]] = []
        self._word_starts: list[int] = []
        self._active_cue = -1
        self._active_char_start = -1
        self._active_char_end = -1

        self._player_state = "stopped"
        self._position_ms = 0
        # FR-4.6 / FR-6.1: the overrun is probed (ffprobe) on a worker, once
        # per key — the track's and the video's stat, never the mix, gain or
        # embed knobs. The property answers from the cache at once; the probe
        # in flight is named by its key, so a newer key drops its result.
        self._overrun_cache: tuple[tuple[Any, ...], int] | None = None
        self._overrun_probe: tuple[Any, ...] | None = None
        self._overrun_seen: tuple[Any, ...] | None = None
        self._overrun_reading = False
        self._cues_cache: list[dict[str, Any]] | None = None
        # Row-level mirror of `cues` for the QML cue list (perf 6.4): a
        # re-import diffs by cue index instead of rebuilding every row.
        self._cue_list = DictListModel(CUE_ROLES, key="index", parent=self)
        # FR-6.2: start-sorted index behind cueIndexAt/syncActiveCueFromVideo,
        # rebuilt whenever the cues it was built from are replaced.
        self._cue_lookup_cues: tuple[Cue, ...] | None = None
        self._cue_lookup_index = _CueLookup(())
        # FR-6.1: speech-bound refinement reads the 16 kHz WAV on a worker; a
        # newer refinement, a project switch or an owner cancel drops a result.
        self._bounds_generation = 0
        # FR-6.1: the picker rows, cached per project.json stat stamp and
        # scanned on a worker when marked dirty (one scan in flight).
        self._project_rows: list[dict[str, Any]] = []
        self._project_stamps: dict[str, tuple[_ProjectStamp, dict[str, Any] | None]] = {}
        self._projects_dirty = True
        self._projects_scanning = False
        self._projects_generation = 0
        self._projects_reading = False
        self._removing_projects: set[str] = set()

        # FR-2.2: one derived state drives every control's gating. It is
        # recomputed from the existing axes whenever one of them notifies.
        self._last_state = ""
        self._last_busy_owner = ""
        for signal in (
            self.loadedChanged,
            self.renderedChanged,
            self.staleChanged,
            self.renderingChanged,
            self.exportingChanged,
            self.aiBusyChanged,
            self.errorTextChanged,
            self.videoChanged,
        ):
            signal.connect(self._refresh_state)

        self.renderedChanged.connect(self._invalidate_overrun)
        self.videoChanged.connect(self._invalidate_overrun)
        self.loadedChanged.connect(self.llmGlossaryChanged.emit)

        self._wire_player()
        self._sweep_media_cache()  # FR-6.3: at startup, on a worker

    # ── player wiring ────────────────────────────────────────────────────────

    def _wire_player(self) -> None:
        with contextlib.suppress(Exception):
            self._player.stateChanged.connect(self._on_player_state_changed)
            self._player.finished.connect(self._on_player_finished)
            self._player.positionChanged.connect(self._on_player_position)
            self._player.durationChanged.connect(self._on_player_duration)
            self._player.errorTextChanged.connect(self._on_player_error)

    def _on_player_state_changed(self) -> None:
        state = str(getattr(self._player, "state", "stopped") or "stopped")
        if state != self._player_state:
            self._player_state = state
            self.playerStateChanged.emit()
        if state in ("stopped", "paused"):
            self._reset_active_span()

    def _on_player_position(self, ms: int) -> None:
        if ms != self._position_ms:
            self._position_ms = ms
            self.positionMsChanged.emit()
        self._update_active_span()

    def _on_player_duration(self, ms: int) -> None:
        # Duration comes from the rendered project (measured at render time);
        # the player's value only confirms it and needs no state change.
        return

    def _on_player_error(self) -> None:
        message = str(getattr(self._player, "errorText", "") or "")
        if message:
            self._set_error(message)

    def _on_player_finished(self) -> None:
        self._reset_active_span()

    # ── model ────────────────────────────────────────────────────────────────

    def _cues_model(self) -> list[dict[str, Any]]:
        if self._cues_cache is None:
            project = self._project
            cues = project.cues if project is not None else ()
            spk_voices = project.speaker_voices if project is not None else {}
            rates = project.cue_rates if project is not None else ()
            adjusted = project.adjusted if project is not None else ()
            offset_ms = int(project.policy.offset_ms) if project is not None else 0
            rate_cap = float(project.policy.rate_cap) if project is not None else 1.5
            is_dub = (project.policy.mode == MODE_DUB) if project is not None else True
            raw_lang = str(getattr(self._app, "synthesisLanguage", "") or "vi").strip()
            lang = "vi" if raw_lang.lower() in ("", "auto") else raw_lang
            default_v = self._effective_voice()
            rows: list[dict[str, Any]] = []
            for i, cue in enumerate(cues):
                fit_rate = round(float(rates[i]), 2) if i < len(rates) else 1.0
                overflow_ms = (
                    max(0, int(adjusted[i].end_ms) - max(0, int(cue.end_ms) + offset_ms))
                    if i < len(adjusted)
                    else 0
                )
                gap_after_ms = (
                    max(0, cues[i + 1].effective_speech_start_ms - cue.effective_speech_end_ms)
                    if i + 1 < len(cues)
                    else 800
                )
                slack_ms = max(0, min(gap_after_ms - 120, 800))
                max_chars = max_chars_for_window(
                    cue.speech_duration_ms,
                    max_rate=rate_cap,
                    language=lang,
                    slack_ms=slack_ms,
                )
                rows.append(
                    {
                        "index": cue.index,
                        "startMs": cue.start_ms,
                        "endMs": cue.end_ms,
                        "startLabel": format_timestamp(cue.start_ms),
                        "endLabel": format_timestamp(cue.end_ms),
                        "text": cue.text,
                        "speaker": cue.speaker,
                        "voice": spk_voices.get(cue.speaker, default_v)
                        if cue.speaker
                        else default_v,
                        "fitRate": fit_rate,
                        "overflowMs": overflow_ms,
                        "overBudget": bool(is_dub and len(cue.text) > max_chars),
                    }
                )
            self._cues_cache = rows
        return self._cues_cache

    def _emit_cues(self) -> None:
        self._cues_cache = None
        self._cue_list.sync(self._cues_model())
        self._cue_lookup()  # rebuilt here, not on the first position tick
        self.cuesChanged.emit()

    def _cue_lookup(self) -> _CueLookup:
        """The bisect index of the current cues (rebuilt when they change)."""
        cues = self._project.cues if self._project is not None else ()
        if cues is not self._cue_lookup_cues:
            self._cue_lookup_index = _CueLookup(cues)
            self._cue_lookup_cues = cues
        return self._cue_lookup_index

    def _set_error(self, message: str) -> None:
        if message != self._error_text:
            self._error_text = message
            self.errorTextChanged.emit()
        if message:
            self._set_hint("")
        if message == "":
            if self._notice_level != "info":
                self._notice_level = "info"
                self.noticeLevelChanged.emit()
        elif self._notice_level == "info":
            self._notice_level = "error"
            self.noticeLevelChanged.emit()

    # ── destroy-confirmation gate (FR-1.1) ───────────────────────────────────

    def _can_apply_now(self) -> bool:
        """True when the change may run without discarding a render.

        A running render counts (FR-1.1): it synthesizes from its start
        snapshot, so a change applied mid-render would leave the knobs out of
        step with the track that lands. Such a change is staged, and a
        confirmation given mid-render waits for the render to end.
        """
        return not self._rendering and not self.rendered

    def _loss_message(self, action: str) -> str:
        return self.tr(
            "{action} sẽ xóa bản lồng tiếng đã tạo và tệp phụ đề đã căn chỉnh. Tiếp tục?"
        ).format(action=action)

    def _stage_invalidation(
        self,
        reason: str,
        action: str,
        apply: Callable[[], None],
        revert_signals: tuple[Any, ...] = (),
        *,
        when: bool | None = None,
        defer_stale: bool = False,
    ) -> bool:
        """Stage ``apply`` behind a confirmation; True when it was staged.

        With nothing to lose the change applies immediately (and returns
        False), so callers can use one linear code path. ``when`` overrides
        the default "a matching render exists" test. ``defer_stale`` keeps
        ``_stale_reason`` untouched until an async AI op actually succeeds.
        """
        should_gate = (not self._can_apply_now()) if when is None else when
        if not should_gate:
            apply()
            return False
        self._pending_invalidation = _PendingInvalidation(
            reason=reason,
            message=self._loss_message(action),
            apply=apply,
            revert_signals=revert_signals,
            defer_stale=defer_stale,
        )
        for signal in revert_signals:
            signal.emit()
        self.pendingInvalidationChanged.emit()
        self.renderInvalidationRequested.emit(reason, self._pending_invalidation.message)
        return True

    @Property(bool, notify=pendingInvalidationChanged)
    def invalidationPending(self) -> bool:
        return self._pending_invalidation is not None

    @Property(str, notify=pendingInvalidationChanged)
    def invalidationReason(self) -> str:
        pending = self._pending_invalidation
        return "" if pending is None else pending.reason

    @Property(str, notify=pendingInvalidationChanged)
    def invalidationMessage(self) -> str:
        pending = self._pending_invalidation
        return "" if pending is None else pending.message

    @Slot()
    def confirmRenderInvalidation(self) -> None:
        """Apply the staged change (the user accepted the loss).

        Confirmed while a render or AI op runs, the change queues in FIFO order
        and runs once the active owner finishes (finished, failed or cancelled)
        (FR-1.1).
        """
        pending = self._pending_invalidation
        if pending is None:
            return
        self._pending_invalidation = None
        self.pendingInvalidationChanged.emit()
        self._deferred_invalidations.append(pending)
        self._apply_deferred_invalidation()

    def _apply_deferred_invalidation(self) -> bool:
        """Run queued confirmed changes once no render/AI op is running; True when any ran."""
        if not self._deferred_invalidations or self._rendering or self._ai_busy:
            return False
        ran = False
        while self._deferred_invalidations and not self._rendering and not self._ai_busy:
            deferred = self._deferred_invalidations.pop(0)
            ran = True
            if not deferred.defer_stale:
                self._stale_reason = deferred.reason
            deferred.apply()
            if not deferred.defer_stale:
                self.staleChanged.emit()
        return ran

    def _drop_deferred_invalidation(self) -> None:
        """Forget confirmed changes whose render/AI op was abandoned (project switch)."""
        deferred = self._deferred_invalidations
        self._deferred_invalidations = []
        for item in deferred:
            for signal in item.revert_signals:
                signal.emit()

    @Slot()
    def rejectRenderInvalidation(self) -> None:
        """Drop the staged change; controls re-read their unchanged values."""
        pending = self._pending_invalidation
        if pending is None:
            return
        self._pending_invalidation = None
        self.pendingInvalidationChanged.emit()
        for signal in pending.revert_signals:
            signal.emit()

    def _discard_pending(self) -> None:
        if self._pending_invalidation is not None:
            self._pending_invalidation = None
            self.pendingInvalidationChanged.emit()

    # ── staleness (FR-1.2) ───────────────────────────────────────────────────

    def _capture_stats(self) -> None:
        """Retain the last measured stats across an invalidation."""
        project = self._project
        if project is None:
            return
        if project.stats is not None:
            self._last_stats = project.stats
            self._last_stats_project_id = project.id
        elif project.id != self._last_stats_project_id:
            self._last_stats = None
            self._last_stats_project_id = ""

    def _reset_staleness(self) -> None:
        changed = bool(self._stale_reason) or self._last_stats is not None
        self._stale_reason = ""
        self._last_stats = None
        self._last_stats_project_id = ""
        if changed:
            self.staleChanged.emit()

    @Property(bool, notify=staleChanged)
    def renderStale(self) -> bool:
        """A rendered track exists on disk but no longer matches the inputs."""
        project = self._project
        if project is None:
            return False
        return self._store.has_track(project.id) and not self.rendered

    @Property(str, notify=staleChanged)
    def renderStaleReason(self) -> str:
        if not self.renderStale:
            return ""
        if self._stale_reason:
            return self.tr(
                "Bản lồng tiếng và phụ đề đã căn chỉnh không còn khớp với thay đổi "
                "({reason}). Hãy tạo lại để xuất."
            ).format(reason=self._stale_action_text(self._stale_reason))
        return self.tr(
            "Bản lồng tiếng đã lưu không khớp với cấu hình hiện tại. Hãy tạo lại để xuất."
        )

    def _stale_action_text(self, reason: str) -> str:
        labels = {
            "mode": self.tr("đổi chế độ"),
            "rate_cap": self.tr("đổi mức nén"),
            "max_gap_ms": self.tr("đổi giới hạn khoảng lặng"),
            "offset_ms": self.tr("đổi độ lệch"),
            "merge_sentences": self.tr("đổi cách gộp câu"),
            "voice": self.tr("đổi giọng đọc"),
            "speaker_voice": self.tr("đổi giọng người nói"),
            "cue_edit": self.tr("sửa phụ đề"),
            "diarization": self.tr("phân tách người nói"),
            "llm": self.tr("tinh chỉnh bằng AI"),
            "asr": self.tr("nhận diện lại phụ đề"),
        }
        return labels.get(reason, reason)

    @Property(bool, notify=renderedChanged)
    def canExportTrack(self) -> bool:
        return self.rendered

    @Property(bool, notify=renderedChanged)
    def canExportSrt(self) -> bool:
        project = self._project
        return self.rendered and project is not None and bool(project.adjusted or project.cues)

    @Property(str, notify=renderedChanged)
    def exportBlockedReason(self) -> str:
        """Why the export actions are unavailable ("" when they are available)."""
        if self._project is None:
            return self.tr("Chưa có dự án phụ đề nào. Hãy nhập tệp để bắt đầu.")
        if self.renderStale:
            return self.renderStaleReason
        if not self.rendered:
            return self.tr("Chưa có bản lồng tiếng để xuất. Hãy tạo âm thanh trước.")
        return ""

    # ── derived state (FR-2.2) ───────────────────────────────────────────────

    def _compute_state(self) -> str:
        if self._exporting:
            return "exporting"
        if self._rendering:
            return "rendering"
        if self._ai_busy:
            return "ai_busy"
        if self._error_text:
            return "error"
        if self.renderStale:
            return "stale"
        if self.rendered:
            return "rendered"
        if self._project is not None:
            return "cues_ready"
        if self.videoPath:
            return "source_only"
        return "empty"

    def _owner_busy(self, except_owner: str = "") -> str:
        """The busy owner other than ``except_owner`` (``""`` when none is).

        FR-1.1: ``ai``, ``render`` and ``export`` exclude one another. Every
        entry slot that would start or feed one of them asks this first.
        """
        for owner, busy in (
            ("export", self._exporting),
            ("render", self._rendering),
            ("ai", self._ai_busy),
        ):
            if busy and owner != except_owner:
                return owner
        return ""

    def _owner_reason(self, owner: str) -> str:
        if owner == "export":
            return self.tr("Đang xuất tệp — chờ hoàn tất.")
        if owner == "render":
            return self.tr("Đang tạo âm thanh — chờ hoàn tất.")
        if owner == "ai":
            return self.tr("Đang chạy tác vụ AI — chờ hoàn tất.")
        return ""

    def _refuse_if_busy(self, except_owner: str = "") -> bool:
        """True (with the reason on the hint channel) when another owner is busy."""
        owner = self._owner_busy(except_owner)
        if not owner:
            return False
        self._set_hint(self._owner_reason(owner))
        return True

    def _refuse_knob(self, revert_signal: Any) -> bool:
        """A knob waits out a render (staged) but refuses AI and export (FR-1.1).

        On refusal the knob's notify signal snaps the control back.
        """
        if not self._refuse_if_busy("render"):
            return False
        revert_signal.emit()
        return True

    def _refresh_state(self) -> None:
        """Recompute the derived state; emit only when it actually changed."""
        state = self._compute_state()
        if state != self._last_state:
            self._last_state = state
            self.stateChanged.emit()
        owner = self._owner_busy()
        if owner != self._last_busy_owner:
            # A "wait for X" hint is moot once X is no longer busy.
            moot_hint = self._owner_reason(self._last_busy_owner)
            self._last_busy_owner = owner
            self.busyOwnerChanged.emit()
            if moot_hint and self._hint_text == moot_hint:
                self._set_hint("")

    @Property(str, notify=stateChanged)
    def state(self) -> str:
        """One of ``empty|source_only|cues_ready|ai_busy|rendering|rendered|stale|error``.

        ``exporting`` is its own state on the same busy axis; :attr:`busyOwner`
        names exactly one of ``ai``/``render``/``export`` at a time (FR-2.2).
        """
        return self._compute_state()

    @Property(str, notify=busyOwnerChanged)
    def busyOwner(self) -> str:
        """``"" | "ai" | "render" | "export"`` — never two at once."""
        return self._owner_busy()

    @Property(str, notify=busyOwnerChanged)
    def busyReason(self) -> str:
        """Why owner-gated actions are unavailable ("" while no owner is busy).

        The same text a refused slot puts on the hint channel (FR-1.1); the
        dock shows it as the disabled Render/Play/Export reason.
        """
        return self._owner_reason(self._owner_busy())

    # ── properties ───────────────────────────────────────────────────────────

    @Property(bool, notify=loadedChanged)
    def loaded(self) -> bool:
        return self._project is not None

    @Property(str, notify=loadedChanged)
    def projectId(self) -> str:
        return "" if self._project is None else self._project.id

    @Property(str, notify=llmGlossaryChanged)
    def llmGlossary(self) -> str:
        return "" if self._project is None else self._project.llm_glossary

    @Slot(str)
    def setLlmGlossary(self, text: str) -> None:
        if self._project is None:
            return
        text = str(text or "")[:4000]
        if text == self._project.llm_glossary:
            return
        if self._save_field(llm_glossary=text):
            self.llmGlossaryChanged.emit()

    def _save_field(self, **changes: Any) -> bool:
        """Persist only ``changes`` onto the latest stored project (FR-1.6 / L1).

        This is a load-modify-save. The in-memory project may be an unrendered
        rebuild for other knobs, or a render's start snapshot. Saving it whole
        overwrote the stored render (stats, adjusted cues, fingerprint,
        ``render_id``), so moving a knob back re-synthesized everything.
        On success the in-memory project takes the change too.
        """
        project = self._project
        if project is None:
            return False
        try:
            with self._store_lock:
                stored = self._store.load(project.id)
                self._store.save(replace(stored if stored is not None else project, **changes))
        except SubtitleProjectError as exc:
            self._set_error(str(exc))
            return False
        self._project = replace(project, **changes)
        return True

    @Property(str, notify=titleChanged)
    def title(self) -> str:
        return "" if self._project is None else self._project.title

    @Property(str, notify=sourcePathChanged)
    def sourcePath(self) -> str:
        return "" if self._project is None else self._project.source_path

    @Property(int, notify=cuesChanged)
    def cueCount(self) -> int:
        return 0 if self._project is None else self._project.cue_count

    @Property("QVariantList", notify=cuesChanged)
    def cues(self) -> list[dict[str, Any]]:
        return self._cues_model()

    @Property(QObject, constant=True)
    def cueModel(self) -> DictListModel:
        """Row-level model of :attr:`cues` for QML views."""
        return self._cue_list

    @Property(int, notify=activeCueChanged)
    def activeCue(self) -> int:
        return self._active_cue

    @Property(int, notify=activeSpanChanged)
    def activeCharStart(self) -> int:
        return self._active_char_start

    @Property(int, notify=activeSpanChanged)
    def activeCharEnd(self) -> int:
        return self._active_char_end

    @Property(bool, notify=renderingChanged)
    def rendering(self) -> bool:
        return self._rendering

    @Property(float, notify=renderProgressChanged)
    def renderProgress(self) -> float:
        return self._render_progress

    @Property(bool, notify=renderedChanged)
    def rendered(self) -> bool:
        project = self._project
        return project is not None and project.rendered and self._store.has_track(project.id)

    @Property(int, notify=durationChanged)
    def durationMs(self) -> int:
        return 0 if self._project is None else self._project.total_ms

    @Property(str, notify=statsChanged)
    def statsSummary(self) -> str:
        stats = None if self._project is None else self._project.stats
        if stats is None and self.renderStale:
            stats = self._last_stats
        if stats is None:
            return ""
        parts = [self.tr("{n} phụ đề").format(n=stats.cues)]
        if stats.compressed:
            parts.append(
                self.tr("{n} nén (tối đa {rate}×)").format(
                    n=stats.compressed, rate=f"{stats.max_rate:.2f}".rstrip("0").rstrip(".")
                )
            )
        if stats.overflowed:
            parts.append(
                self.tr("{n} tràn (tối đa {ms} ms)").format(
                    n=stats.overflowed, ms=stats.max_overflow_ms
                )
            )
        if stats.pushed:
            parts.append(self.tr("{n} đẩy lùi").format(n=stats.pushed))
        return " · ".join(parts)

    @Property(str, notify=playerStateChanged)
    def playerState(self) -> str:
        return self._player_state

    @Property(int, notify=positionMsChanged)
    def positionMs(self) -> int:
        return self._position_ms

    @Property(str, notify=modeChanged)
    def mode(self) -> str:
        return self._mode

    @mode.setter
    def mode(self, value: str) -> None:  # noqa: F811
        value = value if value in MODES else MODE_DUB
        if value == self._mode:
            return
        if self._refuse_knob(self.modeChanged):
            return

        def apply() -> None:
            self._mode = value
            if value == MODE_TRANSCRIPT and not self._merge_sentences:
                # Transcript mode has no rate knob; keep the effective policy honest.
                self._merge_sentences = True
                self.mergeSentencesChanged.emit()
            self.modeChanged.emit()
            self.maxGapMsChanged.emit()
            self.policyChanged.emit()
            self._rebuild_for_policy()

        self._stage_invalidation(
            "mode", self.tr("Đổi chế độ khớp thời gian"), apply, (self.modeChanged,)
        )

    @Property(float, notify=rateCapChanged)
    def rateCap(self) -> float:
        return self._rate_cap

    @rateCap.setter
    def rateCap(self, value: float) -> None:  # noqa: F811
        value = clamp_rate_cap(value)
        if value == self._rate_cap:
            return
        if self._refuse_knob(self.rateCapChanged):
            return

        def apply() -> None:
            self._rate_cap = value
            self.rateCapChanged.emit()
            self.policyChanged.emit()
            self._rebuild_for_policy()

        self._stage_invalidation("rate_cap", self.tr("Đổi mức nén"), apply, (self.rateCapChanged,))

    @Property(int, notify=maxGapMsChanged)
    def maxGapMs(self) -> int:
        if self._max_gap_ms_set:
            return self._max_gap_ms
        # Transcript mode preserves pauses but caps them; dub mode keeps the
        # original pauses exactly (0 == uncapped, align.py documents it).
        return TRANSCRIPT_DEFAULT_MAX_GAP_MS if self._mode == MODE_TRANSCRIPT else 0

    @maxGapMs.setter
    def maxGapMs(self, value: int) -> None:  # noqa: F811
        try:
            value = max(0, min(60_000, int(value)))
        except (TypeError, ValueError):
            return
        if value == self.maxGapMs and self._max_gap_ms_set:
            return
        if self._refuse_knob(self.maxGapMsChanged):
            return

        def apply() -> None:
            self._max_gap_ms = value
            self._max_gap_ms_set = True
            self.maxGapMsChanged.emit()
            self.policyChanged.emit()
            self._rebuild_for_policy()

        self._stage_invalidation(
            "max_gap_ms", self.tr("Đổi giới hạn khoảng lặng"), apply, (self.maxGapMsChanged,)
        )

    @Property(int, notify=offsetMsChanged)
    def offsetMs(self) -> int:
        return self._offset_ms

    @offsetMs.setter
    def offsetMs(self, value: int) -> None:  # noqa: F811
        try:
            value = max(-600_000, min(600_000, int(value)))
        except (TypeError, ValueError):
            return
        if value == self._offset_ms:
            return
        if self._refuse_knob(self.offsetMsChanged):
            return

        def apply() -> None:
            self._offset_ms = value
            self.offsetMsChanged.emit()
            self.policyChanged.emit()
            self._rebuild_for_policy()

        self._stage_invalidation(
            "offset_ms", self.tr("Đổi độ lệch thời gian"), apply, (self.offsetMsChanged,)
        )

    @Property(bool, notify=mergeSentencesChanged)
    def mergeSentences(self) -> bool:
        return self._merge_sentences

    @mergeSentences.setter
    def mergeSentences(self, value: bool) -> None:  # noqa: F811
        value = bool(value)
        if value == self._merge_sentences:
            return
        if self._refuse_knob(self.mergeSentencesChanged):
            return

        def apply() -> None:
            self._merge_sentences = value
            self.mergeSentencesChanged.emit()
            self.policyChanged.emit()
            self._rebuild_for_policy()

        self._stage_invalidation(
            "merge_sentences", self.tr("Đổi cách gộp câu"), apply, (self.mergeSentencesChanged,)
        )

    @Property(str, notify=voiceChanged)
    def voice(self) -> str:
        return self._voice

    @voice.setter
    def voice(self, value: str) -> None:  # noqa: F811
        value = value or ""
        if value == self._voice:
            return
        # No _refuse_knob here: the voice picker writes this one-way (it never
        # re-reads `voice`), so a refusal would leave it showing a voice the
        # render does not use. A new voice changes no cue and no AI input; it
        # still waits out a running render through the staging below.

        def apply() -> None:
            self._voice = value
            self.voiceChanged.emit()
            self.policyChanged.emit()
            self._rebuild_for_policy()

        self._stage_invalidation("voice", self.tr("Đổi giọng đọc"), apply, (self.voiceChanged,))

    @Property("QVariantMap", notify=policyChanged)
    def policySummary(self) -> dict[str, Any]:
        return policy_summary(self._fit_policy())

    @Property(bool, notify=exportingChanged)
    def exporting(self) -> bool:
        return self._exporting

    @Property(float, notify=exportProgressChanged)
    def exportProgress(self) -> float:
        """0.0–1.0 progress of the running video export (burn-in is slow)."""
        return self._export_progress

    @Property(str, notify=errorTextChanged)
    def errorText(self) -> str:
        return self._error_text

    @Property(str, notify=noticeLevelChanged)
    def noticeLevel(self) -> str:
        """Severity of the current ``errorText``: ``info|warning|error``."""
        return self._notice_level

    @Property(str, notify=hintTextChanged)
    def hintText(self) -> str:
        """Non-fatal guidance for an action that could not run (FR-3.6)."""
        return self._hint_text

    @Slot()
    def clearNotice(self) -> None:
        """Dismiss the banner without touching the project."""
        self._set_error("")

    def _set_hint(self, message: str) -> None:
        if message != self._hint_text:
            self._hint_text = message
            self.hintTextChanged.emit()

    def _set_warning(self, message: str) -> None:
        self._notice_level = "warning"
        self.noticeLevelChanged.emit()
        self._set_error(message)

    @Property(str, notify=videoChanged)
    def videoPath(self) -> str:
        if self._project is not None and self._project.video_path:
            return self._project.video_path
        return self._pending_video_path

    @Property(str, notify=videoChanged)
    def videoUrl(self) -> str:
        vp = self.videoPath
        return QUrl.fromLocalFile(vp).toString() if vp else ""

    @Property(bool, notify=videoChanged)
    def hasVideo(self) -> bool:
        return bool(self.videoPath)

    @Property(str, notify=videoChanged)
    def videoName(self) -> str:
        vp = self.videoPath
        return Path(vp).name if vp else ""

    @Property(str, notify=videoChanged)
    def videoMixMode(self) -> str:
        if self._project is not None:
            return self._project.video_mix_mode
        return self._video_mix_mode

    @videoMixMode.setter
    def videoMixMode(self, value: str) -> None:  # noqa: F811
        mode = "replace" if str(value or "") == "replace" else "duck"
        if mode == self.videoMixMode:
            return
        self._video_mix_mode = mode
        if self._project is not None:
            self._save_field(video_mix_mode=mode)
        self.videoChanged.emit()

    @Property(float, notify=videoChanged)
    def videoBgGainDb(self) -> float:
        if self._project is not None:
            return float(self._project.video_bg_gain_db)
        return float(self._video_bg_gain_db)

    @videoBgGainDb.setter
    def videoBgGainDb(self, value: float) -> None:  # noqa: F811
        try:
            gain = max(-36.0, min(0.0, float(value)))
        except (TypeError, ValueError):
            return
        if abs(gain - self.videoBgGainDb) < 1e-6:
            return
        self._video_bg_gain_db = gain
        if self._project is not None:
            self._save_field(video_bg_gain_db=gain)
        self.videoChanged.emit()

    @Property(bool, notify=videoChanged)
    def embedSubtitles(self) -> bool:
        if self._project is not None:
            return bool(self._project.embed_subtitles)
        return bool(self._embed_subtitles)

    @embedSubtitles.setter
    def embedSubtitles(self, value: bool) -> None:  # noqa: F811
        embed = bool(value)
        if embed == self.embedSubtitles:
            return
        self._embed_subtitles = embed
        if self._project is not None:
            self._save_field(embed_subtitles=embed)
        self.videoChanged.emit()

    @Property(str, notify=videoChanged)
    def subtitleEmbedMode(self) -> str:
        """``"soft"`` (player-toggleable track) or ``"burn"`` (drawn into the picture)."""
        if self._project is not None:
            return self._project.subtitle_embed_mode
        return self._subtitle_embed_mode

    @subtitleEmbedMode.setter
    def subtitleEmbedMode(self, value: str) -> None:  # noqa: F811
        mode = "burn" if str(value or "") == "burn" else "soft"
        if mode == self.subtitleEmbedMode:
            return
        self._subtitle_embed_mode = mode
        if self._project is not None:
            self._save_field(subtitle_embed_mode=mode)
        self.videoChanged.emit()

    @Property(bool, notify=videoChanged)
    def softSubtitlesSupported(self) -> bool:
        """False when the attached video's container cannot carry a soft track (AVI)."""
        vp = self.videoPath
        return supports_soft_subtitles(vp) if vp else True

    @Property(int, notify=overrunChanged)
    def videoOverrunMs(self) -> int:
        """How far the rendered dub runs past the video (0 when it fits).

        The exporter deliberately keeps every spoken word, so an overrun shows
        as a frozen tail; the card warns instead of shipping a surprise.
        """
        key = self._overrun_key()
        self._overrun_seen = key
        if key is None:
            return 0
        if self._overrun_probe != key and (
            self._overrun_cache is None or self._overrun_cache[0] != key
        ):
            self._overrun_reading = True
            try:
                self._probe_overrun(key)  # a synchronous runner answers inline
            finally:
                self._overrun_reading = False
        cached = self._overrun_cache
        return cached[1] if cached is not None and cached[0] == key else 0

    def _overrun_key(self) -> tuple[Any, ...] | None:
        """What the overrun depends on: the video's and the track's stat."""
        project = self._project
        vp = self.videoPath
        if project is None or not vp or not project.rendered:
            return None
        wav = self._store.wav_path(project.id)
        video, track = _file_stamp(Path(vp)), _file_stamp(wav)
        if not video or not track:
            return None
        return (str(vp), *video, str(wav), *track)

    def _probe_overrun(self, key: tuple[Any, ...]) -> None:
        """ffprobe the video and the track on a worker (FR-6.1)."""
        self._overrun_probe = key
        video, track = key[0], key[4]
        data_dir = self._data_dir

        def work() -> int:
            return int(dub_overrun_ms(video, track, data_dir=data_dir))

        def settle(value: int) -> None:
            if self._overrun_probe != key:
                return  # a newer key took over
            self._overrun_probe = None
            self._overrun_cache = (key, value)
            if not self._overrun_reading:
                self.overrunChanged.emit()

        def failed(exc: BaseException) -> None:
            logger.debug("overrun probe failed: %s", exc)
            settle(0)  # not retried until the video or the track changes

        try:
            self._run_bg(work, settle, self, on_error=failed)
        except Exception as exc:  # noqa: BLE001
            failed(exc)

    def _invalidate_overrun(self) -> None:
        """Re-announce the overrun only when its inputs really changed.

        ``videoChanged`` also fires for the mix, gain and embed knobs; those
        leave both stats alone, so the cached answer stands.
        """
        if self._overrun_key() != self._overrun_seen:
            self.overrunChanged.emit()

    @Property("QVariantList", notify=speakersChanged)
    def speakers(self) -> list[dict[str, Any]]:
        project = self._project
        if project is None:
            return []
        counts: dict[str, int] = {}
        dur_by_spk: dict[str, int] = {}
        for cue in project.cues:
            if not cue.speaker:
                continue
            counts[cue.speaker] = counts.get(cue.speaker, 0) + 1
            dur_by_spk[cue.speaker] = dur_by_spk.get(cue.speaker, 0) + cue.duration_ms
        default_v = self._effective_voice()
        return [
            {
                "id": spk,
                "label": spk,
                "cueCount": count,
                "voice": project.speaker_voices.get(spk, default_v),
                "sampleDurationMs": dur_by_spk.get(spk, 0),
            }
            for spk, count in counts.items()
        ]

    @Property(bool, notify=speakersChanged)
    def hasSpeakers(self) -> bool:
        return len(self.speakers) > 0

    @Property(bool, notify=aiBusyChanged)
    def aiBusy(self) -> bool:
        return self._ai_busy

    @Property(str, notify=aiBusyChanged)
    def aiStageText(self) -> str:
        return self._ai_stage_text

    @Property(float, notify=aiProgressChanged)
    def aiProgress(self) -> float:
        return self._ai_progress

    # ── policy ───────────────────────────────────────────────────────────────

    def _fit_policy(self) -> FitPolicy:
        if self._mode == MODE_TRANSCRIPT:
            return FitPolicy.transcript(
                offset_ms=self._offset_ms,
                max_gap_ms=self.maxGapMs,
                merge_sentences=self._merge_sentences,
            )
        return FitPolicy.dub(
            rate_cap=self._rate_cap,
            offset_ms=self._offset_ms,
            max_gap_ms=self.maxGapMs,
            merge_sentences=self._merge_sentences,
        )

    def _effective_voice(self) -> str:
        return self._voice or str(getattr(self._app, "defaultVoice", "") or "")

    # ── engine identity (Phase 5 Task 5.3) ──────────────────────────────────

    def _probe_context(self) -> tuple[SynthesisContext | None, bool]:
        """The identity this project would render with: ``(context, refused)``.

        Read-only (``report=False``): a refusal is the render's to report, not
        a knob rebuild's. ``(None, False)`` when the app has no identity seam
        (a bare fake app, smoke scenarios — the track is then fingerprinted
        without one, exactly as before provenance existed).
        """
        probe = getattr(self._app, "submission_context_for", None)
        if not callable(probe):
            return None, False
        try:
            context = probe(self._effective_voice(), report=False)
        except TypeError:  # an app double with the older one-argument seam
            logger.debug("app seam has no read-only context probe", exc_info=True)
            return None, False
        return context, context is None

    def _submission_context(self) -> tuple[SynthesisContext | None, bool]:
        """The identity for a render: ``(context, refused)``, reporting refusals."""
        probe = getattr(self._app, "submission_context_for", None)
        if not callable(probe):
            return None, False
        try:
            context = probe(self._effective_voice())
        except TypeError:  # an app double with the older one-argument seam
            logger.debug("app seam has no context gate", exc_info=True)
            return None, False
        return context, context is None

    def _project_with_context(
        self, project: SubtitleProject, context: SynthesisContext | None
    ) -> SubtitleProject:
        """Re-derive ``project`` for ``context`` (a fresh render identity).

        The fingerprint must follow the CURRENT profile/language/voice, or a
        cached track could be adopted for an engine that never produced it.
        """
        if context is None and project.context is None:
            return replace(
                project,
                fingerprint=render_fingerprint(
                    project.cues,
                    project.policy,
                    project.sample_rate,
                    self._effective_voice(),
                    None,
                    speaker_voices=project.speaker_voices,
                ),
            )
        return replace(
            project,
            context=context,
            fingerprint=render_fingerprint(
                project.cues,
                project.policy,
                project.sample_rate,
                self._effective_voice(),
                context,
                speaker_voices=project.speaker_voices,
            ),
        )

    def _rebuild_for_policy(self) -> None:
        """Re-derive the project from the current knobs (a new fingerprint).

        When the rebuilt fingerprint matches a stored render — e.g. a knob
        moved away and back — the stored project (stats, adjusted cues,
        timeline) is adopted again instead of staying on the fresh one.
        """
        if self._project is None or self._rendering:
            return
        self._capture_stats()
        context, refused = self._probe_context()
        candidate = build_project(
            self._project.source_path,
            self._project.cues,
            self._fit_policy(),
            sample_rate=self._project.sample_rate,
            voice_key=self._effective_voice(),
            title=self._project.title,
            created_at=self._project.created_at,
            context=context,
            video_path=self._project.video_path,
            speaker_voices=self._project.speaker_voices,
            video_mix_mode=self._project.video_mix_mode,
            video_bg_gain_db=self._project.video_bg_gain_db,
            embed_subtitles=self._project.embed_subtitles,
            subtitle_embed_mode=self._project.subtitle_embed_mode,
            project_id=self._project.id,
            llm_glossary=self._project.llm_glossary,
        )
        # A refused combination adopts nothing: its cache belongs to an engine
        # the active profile cannot vouch for.
        cached = None if refused else self._store.cached_render(candidate)
        if cached is not None:
            cached = replace(
                cached,
                video_path=self._project.video_path or cached.video_path,
                speaker_voices=dict(self._project.speaker_voices),
                video_mix_mode=self._project.video_mix_mode,
                video_bg_gain_db=self._project.video_bg_gain_db,
                embed_subtitles=self._project.embed_subtitles,
                subtitle_embed_mode=self._project.subtitle_embed_mode,
                llm_glossary=self._project.llm_glossary,
            )
        self._project = cached or candidate
        self._load_reader()  # restores the measured timeline on a cache hit
        if self._render_progress != 0.0:
            self._render_progress = 0.0
            self.renderProgressChanged.emit()
        # M5 / FR-1.9: a knob re-plans timing, so each row's fitRate,
        # overflowMs and overBudget change even when the cues do not. The
        # cue model diffs rows per role, so no delegate is rebuilt.
        self._emit_cues()
        self.renderedChanged.emit()
        self.durationChanged.emit()
        self.statsChanged.emit()
        self.staleChanged.emit()

    # ── import ───────────────────────────────────────────────────────────────

    def _video_path_digest(self, video: Path) -> str:
        try:
            resolved = str(video.resolve())
        except OSError:
            resolved = str(video)
        return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:8]

    def _managed_srt_path(self, video: Path) -> Path:
        stem = sanitize_filename(video.stem, fallback="video")
        return self._store.root / f"{stem}_{self._video_path_digest(video)}.srt"

    def _media_cache_path(self, video: Path) -> Path:
        stem = sanitize_filename(video.stem, fallback="video")
        return self._store.root / "_media_cache" / f"{stem}_{self._video_path_digest(video)}"

    def _media_cache_dir(self, video: Path) -> Path:
        """``video``'s media-cache entry — a lookup: it creates nothing (FR-6.3).

        The core creates it when it writes there (ASR, diarization, the
        reference-clip scorer); a WAV source never needs one.
        """
        return self._media_cache_path(video)

    def _sweep_media_cache(self) -> None:
        """Evict old media-cache entries on a worker (FR-6.3), sparing the
        active project's (or the staged video's) entry."""
        root = self._store.root / _MEDIA_CACHE_DIRNAME
        if not root.is_dir():
            return
        keep = {self._media_cache_path(Path(video)) for video in (self.videoPath,) if video}

        def work() -> list[Path]:
            return evict_media_cache(root, keep=keep)

        def done(removed: list[Path]) -> None:
            if removed:
                logger.info("media cache: evicted %d entries", len(removed))

        def failed(exc: BaseException) -> None:
            logger.warning("media cache sweep failed: %s", exc)

        try:
            self._run_bg(work, done, self, on_error=failed)
        except Exception as exc:  # noqa: BLE001
            failed(exc)

    def _activate_cues_project(
        self,
        source: Path,
        cues: list[Cue] | tuple[Cue, ...],
        *,
        video_path: str = "",
        speaker_voices: dict[str, str] | None = None,
        title: str | None = None,
        already_refined: bool = False,
    ) -> bool:
        try:
            context, refused = self._probe_context()
            eff_video = video_path or self._pending_video_path
            if not eff_video:
                comp_vid = find_companion_video(source)
                if comp_vid is not None:
                    eff_video = str(comp_vid)
            if title is None and eff_video:
                with contextlib.suppress(OSError):
                    if source.parent.resolve() == self._store.root.resolve():
                        title = Path(eff_video).stem
            # Re-importing the SAME file must not reset the user's saved embed
            # choices: the freshly built project starts from in-memory defaults,
            # so adopt the stored project's video settings when one exists.
            stored = self._store.load(
                build_project(
                    source,
                    cues,
                    self._fit_policy(),
                    sample_rate=DEFAULT_SAMPLE_RATE,
                    voice_key=self._effective_voice(),
                    title=title,
                    context=context,
                ).id
            )
            embed_subs = self._embed_subtitles
            embed_mode = self._subtitle_embed_mode
            mix_mode = self._video_mix_mode
            bg_gain = self._video_bg_gain_db
            if stored is not None:
                embed_subs = stored.embed_subtitles
                embed_mode = stored.subtitle_embed_mode
                mix_mode = stored.video_mix_mode
                bg_gain = stored.video_bg_gain_db
                eff_video = eff_video or stored.video_path
                if speaker_voices is None and stored.speaker_voices:
                    speaker_voices = dict(stored.speaker_voices)
            self._embed_subtitles = embed_subs
            self._subtitle_embed_mode = embed_mode
            self._video_mix_mode = mix_mode
            self._video_bg_gain_db = bg_gain
            base_project = build_project(
                source,
                cues,
                self._fit_policy(),
                sample_rate=DEFAULT_SAMPLE_RATE,
                voice_key=self._effective_voice(),
                title=title,
                context=context,
                video_path=eff_video,
                speaker_voices=speaker_voices,
                video_mix_mode=mix_mode,
                video_bg_gain_db=bg_gain,
                embed_subtitles=embed_subs,
                subtitle_embed_mode=embed_mode,
                llm_glossary=stored.llm_glossary if stored is not None else "",
            )
            cached = None if refused else self._store.cached_render(base_project)
            # FR-6.1: speech bounds come from the cached 16 kHz WAV, read on a
            # worker once the import has landed (see _refine_bounds_later).
            # FR-4.1: skip when run_transcription() already ran single-pass VAD.
            refine_wav: Path | None = None
            if not already_refined and cached is None and eff_video:
                wav_16k = self._media_cache_dir(Path(eff_video)) / _SOURCE_16K
                if wav_16k.is_file() and any(
                    c.speech_start_ms is None or c.speech_end_ms is None for c in cues
                ):
                    refine_wav = wav_16k
            # A stored render may be the refined cues' own: it stays on disk
            # until the refinement lands and decides (adopt it, or save over).
            save_later = (
                refine_wav is not None and not refused and stored is not None and stored.rendered
            )
            project = base_project
            if cached is not None:
                project = replace(
                    cached,
                    video_path=eff_video or cached.video_path,
                    speaker_voices=speaker_voices or cached.speaker_voices,
                    video_mix_mode=self._video_mix_mode,
                    video_bg_gain_db=self._video_bg_gain_db,
                    embed_subtitles=self._embed_subtitles,
                    subtitle_embed_mode=self._subtitle_embed_mode,
                )
            elif not refused and not save_later:
                self._save_imported(stored, project)
        except SubtitleProjectError as exc:
            self._set_error(str(exc))
            return False
        self._pending_video_path = project.video_path
        self._project = project
        self._discard_pending()
        self._drop_deferred_invalidation()
        self._reset_staleness()
        self._cues_dirty = False
        self._load_reader()
        self._reset_active_span()
        self._position_ms = 0
        self.positionMsChanged.emit()
        self._set_error("")
        self.loadedChanged.emit()
        self.titleChanged.emit()
        self.sourcePathChanged.emit()
        self.videoChanged.emit()
        self.speakersChanged.emit()
        self._emit_cues()
        self.renderedChanged.emit()
        self.durationChanged.emit()
        self.statsChanged.emit()
        self.renderProgressChanged.emit()
        self._projects_changed()  # FR-1.9: import and ASR import
        if refine_wav is not None:
            self._refine_bounds_later(project, refine_wav, adopt=not refused, persist=save_later)
        return True

    def _refine_bounds_later(
        self, project: SubtitleProject, wav_16k: Path, *, adopt: bool, persist: bool
    ) -> None:
        """Refine ``project``'s speech bounds from ``wav_16k`` on a worker (FR-6.1).

        Reading the WAV (Silero when installed under the data dir, else an
        energy VAD) blocked the GUI thread for seconds per hour of video. The
        result applies by generation: a newer refinement, a project switch or
        an owner cancel drops it, and so does any change to the cues meanwhile
        (an edit, an AI op) or a render started on them.
        """
        self._bounds_generation += 1
        generation = self._bounds_generation
        pid, original = project.id, project.cues
        data_dir = self._data_dir

        def work() -> tuple[Cue, ...]:
            refined = tuple(refine_cues_speech_bounds(original, wav_16k, data_dir=data_dir))
            _mark_media_used(wav_16k.parent)
            return refined

        def done(refined: tuple[Cue, ...]) -> None:
            self._apply_refined_bounds(generation, pid, original, refined, adopt, persist)

        def failed(exc: BaseException) -> None:
            logger.warning("speech-bound refinement failed: %s", exc)
            done(original)  # the import stands as it was

        try:
            self._run_bg(work, done, self, on_error=failed)
        except Exception as exc:  # noqa: BLE001
            failed(exc)

    def _apply_refined_bounds(
        self,
        generation: int,
        pid: str,
        original: tuple[Cue, ...],
        refined: tuple[Cue, ...],
        adopt: bool,
        persist: bool,
    ) -> None:
        """Land a refinement on the project it was started for (GUI thread)."""
        project = self._project
        if (
            generation != self._bounds_generation
            or project is None
            or project.id != pid
            or project.cues != original
            or self._rendering
        ):
            return
        refined = tuple(refined)
        if refined == original and not persist:
            return
        if refined != original:
            project = replace(
                project,
                cues=refined,
                fingerprint=render_fingerprint(
                    refined,
                    project.policy,
                    project.sample_rate,
                    project.voice_key,
                    project.context,
                    speaker_voices=project.speaker_voices,
                ),
            )
        cached = self._store.cached_render(project) if adopt else None
        if cached is not None:
            project = replace(
                cached,
                video_path=project.video_path or cached.video_path,
                speaker_voices=project.speaker_voices or cached.speaker_voices,
                video_mix_mode=project.video_mix_mode,
                video_bg_gain_db=project.video_bg_gain_db,
                embed_subtitles=project.embed_subtitles,
                subtitle_embed_mode=project.subtitle_embed_mode,
            )
        elif adopt:
            try:
                self._save_imported(self._store.load(pid), project)
            except SubtitleProjectError as exc:
                self._set_error(str(exc))
                return
        if project is self._project:
            return
        self._project = project
        self._load_reader()
        self._emit_cues()
        self.renderedChanged.emit()
        self.durationChanged.emit()
        self.statsChanged.emit()
        self._projects_changed()

    def _save_imported(self, stored: SubtitleProject | None, project: SubtitleProject) -> None:
        """Persist an import that adopted no render (raises SubtitleProjectError).

        FR-1.6 / L1: when the same file is imported again under other knobs,
        the stored project has the same cues and speaks with the same
        voices. Saving the fresh, unrendered project over it lost its render,
        so moving the knobs back re-synthesized everything. Only the settings
        the import changed are written onto the stored project instead.
        """
        with self._store_lock:
            current = self._store.load(project.id)
            if current is None:
                current = stored
            same_audio = (
                current is not None
                and current.cues == project.cues
                and _voiced_speakers(current) == _voiced_speakers(project)
            )
            if not same_audio or current is None:
                self._store.save(project)
                return
            changes = {
                name: getattr(project, name)
                for name in (*_SETTING_FIELDS, "source_path", "speaker_voices")
                if getattr(project, name) != getattr(current, name)
            }
            if changes:
                self._store.save(replace(current, **changes))

    @Slot(str, result=bool)
    def importSrt(self, path: str) -> bool:  # type: ignore[override]
        """Parse an .srt (or video) into a workspace; returns False with ``errorText`` set."""
        source = normalize_local_path(path)
        if is_video_path(source):
            return bool(self.importVideo(str(source)))
        if not str(source) or not source.is_file():
            self._set_error(self.tr("Không tìm thấy tệp phụ đề: {name}").format(name=source.name))
            return False
        notes: list[str] = []
        try:
            cues = read_cues(source, notes=notes)
        except SubtitleError as exc:
            self._set_error(str(exc))
            return False
        except OSError as exc:
            self._set_error(
                self.tr("Không đọc được tệp phụ đề '{name}': {error}").format(
                    name=source.name, error=exc
                )
            )
            return False
        if not cues:
            self._set_error(
                self.tr(
                    "Tệp '{name}' không có phụ đề nào đọc được. "
                    "Hãy kiểm tra định dạng SubRip (.srt)."
                ).format(name=source.name)
            )
            return False
        # FR-1.4: a valid import replaces the project — stop every owner first
        # so none of their late deliveries can land on it.
        self._cancel_owners()
        self._stop_playback()
        return self._activate_with_notes(source, cues, notes)

    @Slot(str, result=bool)
    def importVideo(self, path: str) -> bool:  # type: ignore[override]
        """Import a video file: auto-pairs a companion `.srt` if present, or stages for ASR."""
        source = normalize_local_path(path)
        if not str(source) or not source.is_file():
            self._set_error(self.tr("Không tìm thấy tệp video: {name}").format(name=source.name))
            return False
        self._cancel_owners()  # FR-1.4, as in importSrt
        self._stop_playback()
        self._pending_video_path = str(source)
        companion = find_companion_srt(source)
        if companion is None:
            managed_srt = self._managed_srt_path(source)
            if managed_srt.is_file():
                companion = managed_srt
        if companion is not None:
            notes: list[str] = []
            try:
                cues = read_cues(companion, notes=notes)
            except (SubtitleError, OSError):
                cues = []
            if cues:
                return self._activate_with_notes(companion, cues, notes, video_path=str(source))
        if self._project is not None:
            wav_16k = self._media_cache_dir(source) / _SOURCE_16K
            refine = not self.rendered and wav_16k.is_file()
            # Only the video changes now: the stored render stays (FR-1.6).
            # Its speech bounds follow from a worker (FR-6.1).
            self._save_field(video_path=str(source))
            self._projects_changed()  # the row's hasVideo
            if refine and self._project is not None:
                self._refine_bounds_later(self._project, wav_16k, adopt=True, persist=False)
        self.videoChanged.emit()
        return True

    def _activate_with_notes(
        self, source: Path, cues: list[Cue], notes: list[str], *, video_path: str = ""
    ) -> bool:
        """Activate a user SRT; a guessed encoding is reported as a warning."""
        if not self._activate_cues_project(source, cues, video_path=video_path):
            return False
        if notes:
            self._set_warning("\n".join(notes))
        return True

    @Slot(str, result=bool)
    def attachVideo(self, path: str) -> bool:  # type: ignore[override]
        """Attach a video file to the current subtitle workspace."""
        return bool(self.importVideo(path))

    @Slot()
    def clearVideo(self) -> None:
        """Detach the video file from the current subtitle workspace."""
        if self._refuse_if_busy():
            return
        self._sample_generation += 1
        self._bounds_generation += 1
        self.videoReleaseRequested.emit()
        self._pending_video_path = ""
        if self._project is not None and self._project.video_path:
            self._save_field(video_path="")
        self.videoChanged.emit()

    def _load_reader(self) -> None:
        project = self._project
        if project is None:
            self._timeline = None
            self._words = []
            self._word_starts = []
            return
        text = cues_text(project.cues)
        self._words = word_spans(text)
        self._word_starts = [span[0] for span in self._words]
        # The project id is content-derived, so an unrendered fingerprint can
        # still map to the previous render's timeline on disk — never adopt it.
        self._timeline = self._store.load_timeline(project.id) if project.rendered else None

    @Slot(result=bool)
    def reloadCurrentProject(self) -> bool:
        """Reload the active subtitle project and timeline from disk after Studio save-back."""
        if self._project is None:
            return False
        loaded = self._store.load(self._project.id)
        if loaded is None:
            return False
        self._stop_playback()
        self._project = loaded
        self.llmGlossaryChanged.emit()
        self._load_reader()
        self._reset_stale_span_after_reload()
        self._emit_cues()
        self.renderedChanged.emit()
        self.durationChanged.emit()
        self.statsChanged.emit()
        return True

    def _reset_stale_span_after_reload(self) -> None:
        """Bookkeeping for a project reloaded from disk (shared with openProject)."""
        self._discard_pending()
        self._drop_deferred_invalidation()
        self._reset_staleness()
        self._cues_dirty = False
        self._reset_active_span()
        self._position_ms = 0
        self.positionMsChanged.emit()

    # ── project lifecycle (FR-1.3) ───────────────────────────────────────────

    @Property("QVariantList", notify=projectsChanged)
    def projects(self) -> list[dict[str, Any]]:
        """Every stored workspace, newest first (FR-1.3 picker).

        FR-6.1: served from the scan cache — a read never parses a file. A
        stale cache starts one scan on a worker and answers with the rows it
        has; ``projectsChanged`` follows when the scan changes them.
        """
        active = self._project.id if self._project is not None else ""
        return [{**row, "active": row["id"] == active} for row in self._current_project_rows()]

    @Property(int, notify=projectsChanged)
    def projectCount(self) -> int:
        return len(self._current_project_rows())

    def _projects_changed(self) -> None:
        """The picker list may have changed: announce it and rescan on demand."""
        self._projects_dirty = True
        self.projectsChanged.emit()

    def _current_project_rows(self) -> list[dict[str, Any]]:
        if self._projects_dirty and not self._projects_scanning:
            self._projects_reading = True
            try:
                self._scan_projects()  # a synchronous runner answers inline
            finally:
                self._projects_reading = False
        return self._project_rows

    def _scan_projects(self) -> None:
        """Rescan the workspaces on a worker, parsing only changed project.json."""
        self._projects_dirty = False
        self._projects_scanning = True
        self._projects_generation += 1
        generation = self._projects_generation
        store = self._store
        known = dict(self._project_stamps)

        def work() -> tuple[list[dict[str, Any]], dict[str, Any]]:
            return _scan_project_rows(store, known)

        def done(result: tuple[list[dict[str, Any]], dict[str, Any]]) -> None:
            if generation != self._projects_generation:
                return
            self._projects_scanning = False
            rows, stamps = result
            if self._removing_projects:
                rows = [r for r in rows if r["id"] not in self._removing_projects]
            changed = rows != self._project_rows
            self._project_rows, self._project_stamps = rows, stamps
            # A scan answered inside the read needs no second announcement;
            # one finished later does, and so does a change made meanwhile.
            if (changed or self._projects_dirty) and not self._projects_reading:
                self.projectsChanged.emit()

        def failed(exc: BaseException) -> None:
            if generation == self._projects_generation:
                self._projects_scanning = False
            logger.warning("subtitle project scan failed: %s", exc)

        try:
            self._run_bg(work, done, self, on_error=failed)
        except Exception as exc:  # noqa: BLE001
            failed(exc)

    @Slot(str, result=bool)
    def openProject(self, project_id: str) -> bool:
        """Reopen a stored workspace, restoring its knobs and measured timeline."""
        pid = str(project_id or "")
        if pid in self._removing_projects:
            self._set_error(self.tr("Không mở được dự án phụ đề đã chọn."))
            return False
        loaded = self._store.load(pid)
        if loaded is None:
            self._set_error(self.tr("Không mở được dự án phụ đề đã chọn."))
            return False
        if loaded.rendered and (
            loaded.render_id != self._store.track_render_id(pid)
            or not fingerprint_matches_inputs(loaded)
        ):
            # FR-5.7 / speaker-voice preservation: a commit cut off before the
            # track promote or a speaker voice changed against a preserved render
            # must reopen as unrendered/stale rather than falsely rendered.
            loaded = replace(loaded, total_ms=0, stats=None, adjusted=(), cue_rates=())
        self.videoReleaseRequested.emit()
        self._cancel_owners()
        self._stop_playback()
        policy = loaded.policy
        self._mode = policy.mode
        self._rate_cap = policy.rate_cap
        self._max_gap_ms = policy.max_gap_ms
        self._max_gap_ms_set = True
        self._offset_ms = policy.offset_ms
        self._merge_sentences = policy.merge_sentences
        self._voice = loaded.voice_key
        self._video_mix_mode = loaded.video_mix_mode
        self._video_bg_gain_db = loaded.video_bg_gain_db
        self._embed_subtitles = loaded.embed_subtitles
        self._subtitle_embed_mode = loaded.subtitle_embed_mode
        self._project = loaded
        self._pending_video_path = loaded.video_path
        self._set_error("")
        self._load_reader()
        self._reset_stale_span_after_reload()
        for signal in (
            self.modeChanged,
            self.rateCapChanged,
            self.maxGapMsChanged,
            self.offsetMsChanged,
            self.mergeSentencesChanged,
            self.voiceChanged,
            self.videoChanged,
            self.policyChanged,
            self.loadedChanged,
            self.titleChanged,
            self.sourcePathChanged,
        ):
            signal.emit()
        self.speakersChanged.emit()
        self._emit_cues()
        self.renderedChanged.emit()
        self.durationChanged.emit()
        self.statsChanged.emit()
        self.renderProgressChanged.emit()
        self._projects_changed()
        return True

    @Slot(str, result=bool)
    def removeProject(self, project_id: str) -> bool:
        """Delete a stored workspace; removing the active one returns to empty.

        FR-1.4 / M7 / VieNeuTTSApp-c64z: cancel → clear → release the video on
        the GUI thread, then flush the ordered unit worker, delete the folder,
        and prune unreferenced managed SRT / media cache on the background
        runner so neither ``OrderedExecutor.flush()`` nor ``shutil.rmtree`` /
        ``store.list_projects()`` ever blocks the GUI thread.
        """
        pid = str(project_id or "")
        if self._project is not None and self._project.id == pid:
            self._cancel_owners()
            self._clear_workspace(release_video=False)
        self.videoReleaseRequested.emit()
        self._removing_projects.add(pid)

        store = self._store
        store_lock = self._store_lock
        units_exec = self._units_exec
        active_video_path = self.videoPath
        settled = False
        failed_sync = False

        def work() -> None:
            # The ordered worker closes any aborted track before rmtree.
            units_exec.flush()
            with store_lock:
                removed = store.load(pid)
            store.remove(pid)
            if removed is not None:
                self._prune_unreferenced_media(removed, active_video_path=active_video_path)

        def done(_result: None) -> None:
            nonlocal settled
            settled = True
            self._removing_projects.discard(pid)
            self._project_stamps.pop(pid, None)
            self._project_rows = [row for row in self._project_rows if row["id"] != pid]
            self._projects_changed()

        def failed(exc: BaseException) -> None:
            nonlocal settled, failed_sync
            settled = True
            failed_sync = True
            self._removing_projects.discard(pid)
            self._set_error(str(exc))
            self._projects_changed()

        try:
            self._run_bg(work, done, self, on_error=failed)
        except Exception as exc:  # noqa: BLE001 - a rejected pool must not drop state
            failed(exc)
            return False
        if not settled:
            # Async pool: hide the row right away without causing a double emit
            # under synchronous test runners.
            filtered = [row for row in self._project_rows if row["id"] != pid]
            if len(filtered) != len(self._project_rows):
                self._project_rows = filtered
                self.projectsChanged.emit()
        return not failed_sync

    def _prune_unreferenced_media(
        self, removed: SubtitleProject, *, active_video_path: str | None = None
    ) -> None:
        """Drop ``removed``'s managed SRT and media cache unless still referenced.

        Runs on a worker thread from :meth:`removeProject` (walks
        ``store.list_projects()`` and ``shutil.rmtree``).
        """
        remaining = self._store.list_projects()
        root = self._store.root
        source = Path(removed.source_path)
        with contextlib.suppress(OSError):
            managed = source.suffix.lower() == ".srt" and source.parent.resolve() == root.resolve()
            if managed and not any(Path(p.source_path) == source for p in remaining):
                source.unlink(missing_ok=True)
        if not removed.video_path:
            return
        cache = self._media_cache_path(Path(removed.video_path))
        in_use = [p.video_path for p in remaining if p.video_path]
        staged_video = self.videoPath if active_video_path is None else active_video_path
        if staged_video:  # e.g. a video staged for ASR with no project yet
            in_use.append(staged_video)
        if all(self._media_cache_path(Path(video)) != cache for video in in_use):
            shutil.rmtree(cache, ignore_errors=True)

    @Slot()
    def refreshProjects(self) -> None:
        """Rescan on the picker's request (a file another window changed)."""
        self._projects_changed()

    # ── rendering ────────────────────────────────────────────────────────────

    @Slot()
    def render(self) -> None:
        """Render the current project (cached tracks are reused).

        The engine identity is snapshotted here — the one place that produces
        audio — so a track rendered by another profile/language/voice is
        re-rendered instead of adopted, and an unsupported combination fails
        with the capability table's own reason.
        """
        project = self._project
        if project is None or self._rendering or self._refuse_if_busy("render"):
            return
        if not any(cue.speakable for cue in project.cues):
            # Only sound cues, ♪ or symbols: there is nothing to dub, and the
            # "track" would be silence (or empty, which finish() refuses).
            self._play_after_render = False
            self._set_error(
                self.tr(
                    "Phụ đề không có lời thoại nào để lồng tiếng "
                    "(chỉ có chú thích âm thanh, ♪ hoặc ký hiệu)."
                )
            )
            return
        context, refused = self._submission_context()
        if refused:
            self._set_error(
                str(getattr(self._app, "errorText", "") or "")
                or self.tr("Không thể tạo tác vụ tổng hợp.")
            )
            return
        probe = getattr(self._app, "submission_context_for", None)
        if callable(probe):
            used_speakers = {c.speaker for c in project.cues if c.speaker}
            for spk in sorted(used_speakers):
                spk_voice = (project.speaker_voices.get(spk) or "").strip()
                if spk_voice:
                    try:
                        spk_ctx = probe(spk_voice)
                    except TypeError:
                        break
                    if spk_ctx is None:
                        self._set_error(
                            str(getattr(self._app, "errorText", "") or "")
                            or self.tr("Giọng đọc '{voice}' của '{speaker}' không hợp lệ.").format(
                                voice=spk_voice, speaker=spk
                            )
                        )
                        return
        project = self._project_with_context(project, context)
        self._project = project
        cached = self._store.cached_render(project)
        if cached is not None:
            # A matching track exists: adopt the stored project (stats,
            # adjusted cues, measured timeline), never re-synthesize.
            self._project = cached
            self._reset_staleness()
            self._cues_dirty = False
            self._load_reader()
            self._emit_cues()
            self.renderedChanged.emit()
            self.durationChanged.emit()
            self.statsChanged.emit()
            self._after_render_ready()
            return
        if project.rendered:
            # The stored track belongs to another identity: its measured
            # alignment is stale, so the surface reports unrendered until the
            # new track lands (the same posture as a policy change).
            self._capture_stats()
            if not self._stale_reason:
                self._stale_reason = "voice"
            project = replace(project, total_ms=0, stats=None, adjusted=())
            self._project = project
            self._load_reader()  # drops the previous track's timeline
            self.renderedChanged.emit()
            self.durationChanged.emit()
            self.statsChanged.emit()
            self.staleChanged.emit()
        # Release QMediaPlayer's handle on any previous track.wav before
        # starting a render that will promote a replacement (Windows WinError 32).
        self._stop_playback()
        self._units = speech_units(project.cues, merge=project.policy.merge_sentences)
        self._unit_index = 0
        self._unit_progress = 0.0
        self._render_progress = 0.0
        # FR-1.6: the commit merges against the latest stored project (or this
        # render's start snapshot when project.json is absent).
        with self._store_lock:
            base_snapshot = self._store.load(project.id) or project
        commit = _RenderCommitStore(self._store, base_snapshot, self._store_lock)
        renderer = SubtitleTrackRenderer(commit, project)  # type: ignore[arg-type]
        try:
            renderer.open()
        except Exception as exc:  # noqa: BLE001 - a raw OSError must never escape a slot
            logger.exception("subtitle render failed to open its track file")
            with contextlib.suppress(Exception):
                renderer.abort()
            self._set_error(self.tr("Không thể mở tệp ghi phụ đề: {error}").format(error=exc))
            return
        self._render_generation += 1
        self._renderer = renderer
        self._render_commit = commit
        self._render_project = project
        self._render_voice = self._effective_voice()
        # FR-5.1: one clip cache per render — units already synthesized under
        # the same inputs are re-placed from it instead of re-synthesized.
        self._render_cache = self._store.unit_cache(project.id)
        self._render_voice_stamps = {}
        self._render_fingerprints = {}
        self._rendering = True
        self._set_error("")
        self.renderingChanged.emit()
        self.renderProgressChanged.emit()
        self._submit_next_unit()

    @Slot()
    def cancelRender(self) -> None:
        """End the render now, whatever its synthesis job's state (FR-1.5 / M1).

        Waiting for the job's ``cancelled`` terminal left the render running
        when that job had already completed: its ``completed`` terminal then
        submitted the next unit. ``_fail_render`` cancels the in-flight job,
        voids queued placements (generation) and forgets ``_job_id``, so the
        late terminal is released unread.
        """
        self._play_after_render = False
        if self._rendering or self._job_id is not None:
            self._fail_render("")

    def _cancel_owners(self) -> None:
        """Stop render, AI and export before the project is replaced or removed.

        FR-1.4: each one's late delivery is then void — the bumped
        generations drop it, and AI deliveries also compare the captured
        ``project_id`` (``_ai_delivery_ok``).
        """
        self._stop_render()
        self.cancelAiTask()
        self.cancelExport()
        self._sample_generation += 1  # a pending speaker audition
        self._bounds_generation += 1  # a pending speech-bound refinement

    @Slot()
    def cancelExport(self) -> None:
        """Cancel the running export (FR-1.4): unlatch the tab immediately.

        FR-1.7: bumping the generation cancels this export only. A running
        ffmpeg polls it and stops, a copy not yet written is skipped, and the
        stale callback removes whatever landed. An export started next has
        its own generation, so it is never cancelled by this one. Cancelling
        while idle is a no-op.
        """
        if not self._exporting:
            return
        self._export_generation += 1
        self._exporting = False
        self._export_progress = 0.0
        self.exportingChanged.emit()
        self.exportProgressChanged.emit()
        self.exportFinished.emit("", self.tr("Đã hủy xuất."))

    def _stop_render(self) -> None:
        self._play_after_render = False
        if self._job_id is not None:
            with contextlib.suppress(Exception):
                self._app.cancel_job(self._job_id)
            self._job_id = None
        self._abort_renderer()
        # The caller replaces or clears the project: a change confirmed for
        # this render no longer has a render to wait for.
        self._drop_deferred_invalidation()
        if self._rendering:
            self._rendering = False
            self._render_progress = 0.0
            self.renderingChanged.emit()
            self.renderProgressChanged.emit()

    def _submit_next_unit(self) -> None:
        # FR-1.1: text, speaker voices and identity all come from the start
        # snapshot the renderer places against — never from self._project.
        project = self._render_project
        if project is None or self._renderer is None:
            self._fail_render(self.tr("Không thể tạo tác vụ tổng hợp."))
            return
        # A unit with nothing to speak (a sound cue, ♪ or emoji only — always
        # a unit of its own) is placed as silence; synthesized alone, its empty
        # clip failed the whole render. A unit whose clip is cached (FR-5.1)
        # is re-placed from it. Neither is synthesized. A loop, not recursion:
        # a long run of such units must not grow the stack.
        generation = self._render_generation
        while self._unit_index < len(self._units):
            unit = self._units[self._unit_index]
            if not any(project.cues[index].speakable for index in unit):
                self._queue_placement(unit, "")
            else:
                request = self._unit_request(project, unit)
                if request is None:
                    return  # refused: the render failed
                cache = self._render_cache
                if (
                    not request.key
                    or cache is None
                    or not cache.contains(request.key, touch_disk=False)
                ):
                    self._submit_unit(request)
                    return
                self._queue_placement(unit, request.key)
            if generation != self._render_generation:
                return  # its placement failed (inline): the render is over
        self._finish_render()

    def _unit_request(self, project: SubtitleProject, unit: tuple[int, ...]) -> _UnitRequest | None:
        """``unit``'s text, voice, identity and clip key; ``None`` once refused."""
        text = " ".join(project.cues[index].text for index in unit).strip()
        first_cue = project.cues[unit[0]] if unit else None
        default_voice = self._render_voice
        unit_voice = (
            project.speaker_voices.get(first_cue.speaker, "")
            if first_cue is not None and first_cue.speaker
            else ""
        ) or default_voice
        context = project.context
        if unit_voice and unit_voice != default_voice:
            probe = getattr(self._app, "submission_context_for", None)
            if callable(probe):
                try:
                    alt_ctx = probe(unit_voice, report=False)
                except TypeError:
                    alt_ctx = None
                else:
                    if alt_ctx is None:
                        self._fail_render(
                            self.tr("Giọng đọc '{voice}' không hợp lệ cho hồ sơ hiện tại.").format(
                                voice=unit_voice
                            )
                        )
                        return None
                    context = alt_ctx
        key = ""
        if context is not None:
            stamp = self._render_voice_stamps.get(unit_voice)
            if stamp is None:
                voices_file = self._data_dir / "voices" / VOICES_FILENAME
                stamp = self._render_voice_stamps[unit_voice] = _voice_stamp(
                    voices_file, unit_voice
                )
            fingerprint = self._render_fingerprints.get(context)
            if fingerprint is None:
                fingerprint = self._render_fingerprints[context] = context.fingerprint()
            key = UnitClipCache.key(
                text,
                voice_id=unit_voice,
                voice_stamp=stamp,
                profile=context.profile,
                model_revision=context.model_revision,
                speed=context.generation.speed,
                context_fingerprint=fingerprint,
            )
        return _UnitRequest(text, unit_voice, context, key)

    def _submit_unit(self, request: _UnitRequest) -> None:
        """Hand one unit to the engine; its terminal comes back to this listener."""
        submit = getattr(self._app, "submit_stream_for_listener", None)
        if not callable(submit):
            self._fail_render(self.tr("Không thể tạo tác vụ tổng hợp."))
            return
        voice = request.voice or None
        try:
            if request.context is None:
                job_id = submit(request.text, voice, self, kind="bulk")
            else:
                job_id = submit(request.text, voice, self, kind="bulk", context=request.context)
        except Exception as exc:  # noqa: BLE001 - engine seam errors are render failures
            logger.exception("submitting a subtitle synthesis unit failed")
            self._fail_render(self.tr("Không thể tạo tác vụ tổng hợp: {error}").format(error=exc))
            return
        if not job_id:
            self._fail_render(self.tr("Không thể tạo tác vụ tổng hợp."))
            return
        self._job_id = job_id
        self._unit_key = request.key
        self._unit_progress = 0.0

    # ── synthesis-listener contract (called by AppController) ────────────────

    def on_synthesis_progress(self, event: Any) -> None:
        if getattr(event, "job_id", None) != self._job_id:
            return
        total = int(getattr(event, "total", 0) or 0)
        done = int(getattr(event, "done", 0) or 0)
        self._unit_progress = (done / total) if total > 0 else 0.0
        self._emit_progress()

    def on_synthesis_chunk(self, event: Any) -> None:
        # Subtitle renders are file-bound; the live-audio lane is not used.
        return

    def on_synthesis_terminal(self, event: Any) -> None:
        job_id = getattr(event, "job_id", None)
        if job_id is None or job_id != self._job_id:
            self._release_artifact(getattr(event, "value", None))
            return
        self._job_id = None
        state = str(getattr(event, "state", "") or "")
        if state == "completed":
            self._consume_unit(getattr(event, "value", None), job_id)
        elif state == "cancelled":
            self._release_artifact(getattr(event, "value", None))
            self._fail_render("")  # user cancel: no error banner
        else:
            self._release_artifact(getattr(event, "value", None))
            message = str(getattr(event, "error", "") or "") or self.tr("Tổng hợp thất bại.")
            self._fail_render(message)

    def _consume_unit(self, artifact: Any, expected_job_id: str) -> None:
        """Hand a synthesized unit to the ordered worker, then synthesize the next.

        Placement (WAV read → per-cue split → time-stretch → track write) runs
        on ``_units_exec`` in submission order while the engine already works
        on the following unit; failures come back here and fail the render.
        The raw clip is cached first (FR-5.1), even when the render has moved
        on meanwhile, so a retry after a failure or cancel resumes there.
        """
        project = self._render_project
        renderer = self._renderer
        if project is None or renderer is None:
            self._release_artifact(artifact)
            return
        unit = self._units[self._unit_index]
        if not isinstance(artifact, SynthesisArtifact) or artifact.job_id != expected_job_id:
            self._release_artifact(artifact)
            self._fail_render(self.tr("Tệp âm thanh vừa tạo không hợp lệ."))
            return
        generation = self._render_generation
        cache = self._render_cache if self._unit_key else None
        key = self._unit_key

        def work() -> None:
            try:
                if generation != self._render_generation and cache is None:
                    return  # dropped, with nothing worth keeping
                audio = self._unit_audio(project, artifact)
                if cache is not None and audio is not None:
                    # A cache write failure only costs a re-synthesis later.
                    with contextlib.suppress(SubtitleProjectError):
                        cache.put(key, audio, project.sample_rate)
                if generation == self._render_generation:  # else: dropped
                    self._place_audio(renderer, unit, audio)
            finally:
                self._release_artifact(artifact)

        def placed(_result: None) -> None:
            return None

        def failed(exc: BaseException) -> None:
            if generation == self._render_generation:
                self._fail_render(str(exc))

        self._units_exec.submit(work, placed, failed)
        self._unit_index += 1
        self._unit_progress = 0.0
        self._emit_progress()
        self._submit_next_unit()

    def _queue_placement(self, unit: tuple[int, ...], key: str) -> None:
        """Queue ``unit`` on the ordered worker without synthesizing it.

        ``key`` names its cached clip; ``""`` places it as silence. It goes
        through the same worker as every placement, so it lands in cue order,
        and counts as one finished unit of progress.
        """
        renderer = self._renderer
        project = self._render_project
        cache = self._render_cache
        generation = self._render_generation

        def work() -> None:
            if generation != self._render_generation or renderer is None or project is None:
                return
            audio = None
            if key:
                audio = None if cache is None else cache.get(key, project.sample_rate)
                if audio is None:
                    # Evicted or unreadable since the lookup: drop the entry
                    # so the retry synthesizes this unit again.
                    path = None if cache is None else cache.path_for(key)
                    if path is not None:
                        with contextlib.suppress(OSError):
                            path.unlink(missing_ok=True)
                    raise SubtitleProjectError(
                        self.tr(
                            "Không đọc được âm thanh đã lưu của một đoạn; "
                            "hãy tạo lại để tổng hợp lại đoạn đó."
                        )
                    )
            self._place_audio(renderer, unit, audio)

        def placed(_result: None) -> None:
            return None

        def failed(exc: BaseException) -> None:
            if generation == self._render_generation:
                self._fail_render(str(exc))

        self._units_exec.submit(work, placed, failed)
        self._unit_index += 1
        self._unit_progress = 0.0
        self._emit_progress()

    def _unit_audio(self, project: SubtitleProject, artifact: SynthesisArtifact) -> Any:
        """Worker thread: a synthesized unit's audio; ``None`` when it is empty.

        Raises with the banner text when the artifact is missing or unreadable.
        """
        if artifact.samples <= 0:
            return None  # the engine spoke nothing: the unit is placed silent
        if not artifact.path.is_file():
            raise SubtitleProjectError(self.tr("Tệp âm thanh vừa tạo không hợp lệ."))
        try:
            audio, sample_rate = read_wav(artifact.path)
        except Exception as exc:
            logger.exception("reading synthesized subtitle unit failed")
            raise SubtitleProjectError(
                self.tr("Không đọc được âm thanh vừa tạo: {error}").format(error=exc)
            ) from exc
        if sample_rate != project.sample_rate:
            raise SubtitleProjectError(
                self.tr("Âm thanh vừa tạo có tần số lấy mẫu không hỗ trợ ({rate} Hz).").format(
                    rate=sample_rate
                )
            )
        return audio if audio.size else None

    def _place_audio(
        self, renderer: SubtitleTrackRenderer, unit: tuple[int, ...], audio: Any
    ) -> None:
        """Worker thread: place one unit (``None`` = silence); raises with the banner text."""
        if audio is None:
            for index in unit:
                renderer.add_silent_cue(index)
            return
        try:
            renderer.add_unit_clip(unit, audio, split_fn=split_unit_audio)
        except SubtitleProjectError:
            raise
        except Exception as exc:
            logger.exception("placing a synthesized subtitle unit failed")
            raise SubtitleProjectError(
                self.tr("Không ghép được âm thanh vào phụ đề: {error}").format(error=exc)
            ) from exc

    def _emit_progress(self) -> None:
        total = len(self._units) or 1
        progress = min(1.0, (self._unit_index + self._unit_progress) / total)
        if progress != self._render_progress:
            self._render_progress = progress
            self.renderProgressChanged.emit()

    def _finish_render(self) -> None:
        """Queue the track finish behind every placement (ordered worker)."""
        renderer = self._renderer
        project = self._render_project
        if renderer is None or project is None:
            self._fail_render(self.tr("Tổng hợp thất bại."))
            return
        # Ensure playback is stopped before renderer.finish() replaces track.wav
        # on disk (Windows keeps QMediaPlayer's file handle locked otherwise).
        self._stop_playback()
        generation = self._render_generation
        store = self._store
        commit = self._render_commit
        promoted: list[bool] = []

        def work() -> tuple[SubtitleProject, Any] | None:
            if generation != self._render_generation:
                return None  # cancelled while queued: the abort follows
            # Promote track.wav, save the timeline and the measured project
            # (merged onto what was saved meanwhile: ``_RenderCommitStore``).
            result = renderer.finish()
            promoted.append(True)
            return store.require(project.id), result.stats

        def finished(outcome: tuple[SubtitleProject, Any] | None) -> None:
            if generation != self._render_generation or outcome is None:
                return
            loaded, stats = outcome
            # What this tab changed since the worker read the store — the
            # store holds it already (``_save_field``) — wins over the read.
            loaded, edit = _merge_onto_render(loaded, project, self._project)
            edit = edit or (commit.kept_edit if commit is not None else "")
            # The renderer is done: the promoted track is live.
            self._renderer = None
            self._render_commit = None
            self._render_project = None
            self._render_cache = None
            self._project = loaded
            self._reset_staleness()
            if edit:
                # An edit made during the render won over its commit: the new
                # track is already outdated (FR-1.6). Keep its stats on show.
                self._last_stats = stats
                self._last_stats_project_id = loaded.id
                self._stale_reason = edit
                self._play_after_render = False
            self._cues_dirty = edit == "cue_edit"
            self._load_reader()
            self._rendering = False
            self._render_progress = 1.0
            self.renderingChanged.emit()
            self.renderProgressChanged.emit()
            if edit:
                self._rebuild_for_policy()  # the edited inputs' fresh plan
            self._emit_cues()
            self.renderedChanged.emit()
            self.durationChanged.emit()
            self.statsChanged.emit()
            self.staleChanged.emit()
            self.llmGlossaryChanged.emit()
            self.speakersChanged.emit()
            if self._apply_deferred_invalidation():
                # A change confirmed mid-render already outdated this track.
                self._play_after_render = False
            self._projects_changed()  # the row's rendered/duration (FR-1.9)
            self._after_render_ready()

        def failed(exc: BaseException) -> None:
            if generation != self._render_generation:
                return
            if promoted:
                # A reload failure after finish(): the promoted track is
                # live, so the finished renderer must NOT be aborted.
                self._renderer = None
            if not isinstance(exc, SubtitleProjectError):
                logger.error("finishing the subtitle track failed", exc_info=exc)
                message = self.tr("Không thể hoàn tất tệp phụ đề âm thanh: {error}").format(
                    error=exc
                )
            else:
                message = str(exc)
            self._fail_render(message)

        self._units_exec.submit(work, finished, failed)

    def _abort_renderer(self) -> None:
        """Discard the partial track on the ordered worker (after queued work).

        Bumping the generation first makes every queued placement/finish of
        this render a no-op, so the abort never races a write in flight.
        """
        renderer = self._renderer
        self._renderer = None
        self._render_commit = None
        self._render_project = None
        self._render_cache = None
        self._render_generation += 1
        if renderer is None:
            return

        def ignore(_result: Any) -> None:
            return None

        def report(exc: BaseException) -> None:
            logger.error("subtitle render abort failed", exc_info=exc)

        self._units_exec.submit(renderer.abort, ignore, report)

    def _fail_render(self, message: str) -> None:
        self._abort_renderer()
        if self._job_id is not None:
            # Synthesis overlaps placement: a unit may be in flight when an
            # earlier one fails to place.
            with contextlib.suppress(Exception):
                self._app.cancel_job(self._job_id)
            self._job_id = None
        self._play_after_render = False
        self._rendering = False
        self._render_progress = 0.0
        self.renderingChanged.emit()
        self.renderProgressChanged.emit()
        self._apply_deferred_invalidation()
        if message:
            self._set_error(message)

    def _after_render_ready(self) -> None:
        self.renderedChanged.emit()
        if self._play_after_render:
            self._play_after_render = False
            self._play_track()

    def _release_artifact(self, value: Any) -> None:
        """Delete an interactive-store artifact WAV — only under OUR data dir.

        Never a workspace file: a cached unit clip (FR-5.1) or a track
        outlives every render that placed it.
        """
        if not isinstance(value, SynthesisArtifact):
            return
        try:
            path = value.path.resolve()
            root = self._data_dir.resolve()
            if root == path or root not in path.parents:
                return
            workspaces = getattr(self._store, "root", None)
            if workspaces is not None and Path(workspaces).resolve() in path.parents:
                return
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("could not release subtitle artifact %s", value.path)

    # ── playback + karaoke ───────────────────────────────────────────────────

    @Slot()
    def play(self) -> None:
        project = self._project
        if project is None:
            return
        if self._rendering:
            self._play_after_render = True
            return
        cached = self._store.cached_render(project)
        if cached is None:
            if self._refuse_if_busy("render"):  # playing would start a render
                return
            self._play_after_render = True
            self._set_hint(self.tr("Chưa có bản âm thanh — đang tạo trước khi phát."))
            self.render()
            return
        self._project = cached
        if self._timeline is None:
            self._load_reader()
        self._play_track()

    def _play_track(self) -> None:
        project = self._project
        if project is None:
            return
        wav = self._store.wav_path(project.id)
        if not wav.is_file():
            self._set_error(self.tr("Chưa có tệp âm thanh để phát."))
            return
        self._sample_generation += 1  # the dub supersedes a pending audition
        self._play_file(wav)

    def _play_file(self, path: Path) -> bool:
        """The guarded playback path shared by the dub track and auditions (L6).

        A player that raises (no audio device, a broken backend) sets the
        error banner instead of escaping the QML slot.
        """
        self._reset_active_span()
        try:
            return self._player.play(str(path)) is not False
        except Exception:  # noqa: BLE001 - playback must never crash the UI
            logger.exception("subtitle playback failed")
            self._set_error(self.tr("Hệ thống này không phát được âm thanh."))
            return False

    @Slot()
    def pause(self) -> None:
        with contextlib.suppress(Exception):
            self._player.pause()

    @Slot()
    def resume(self) -> None:
        with contextlib.suppress(Exception):
            self._player.resume()

    @Slot()
    def stopPlay(self) -> None:
        self._sample_generation += 1  # a pending audition must not start after this
        self._stop_playback()

    def _stop_playback(self) -> None:
        with contextlib.suppress(Exception):
            self._player.stop()
        self._reset_active_span()

    @Slot()
    def notifyVideoPreviewPlaying(self) -> None:
        """Stop active dub or speaker-sample playback when source video playback begins."""
        self._sample_generation += 1  # ... and keep a pending audition from starting
        if (
            self._player_state != "stopped"
            or str(getattr(self._player, "state", "stopped") or "stopped") != "stopped"
        ):
            self._stop_playback()

    @Slot(int, result=int)
    def cueIndexAt(self, ms: int) -> int:
        """Index of the first cue spanning ``ms`` (``-1`` in silence) — a bisect
        (FR-6.2), so the video preview never scans rows per position tick."""
        return self._cue_lookup().index_at(int(ms))

    @Slot(int)
    def syncActiveCueFromVideo(self, ms: int) -> None:
        """Highlight the cue spanning ``ms`` during source-video playback/scrubbing."""
        project = self._project
        if project is None or self._player_state == "playing":
            return
        pos = max(0, int(ms))
        if pos != self._position_ms:
            self._position_ms = pos
            self.positionMsChanged.emit()
        matched = self._cue_lookup().index_at(pos)
        if matched != self._active_cue:
            self._active_cue = matched
            self.activeCueChanged.emit()

    @Slot(int)
    def seek(self, ms: int) -> None:
        with contextlib.suppress(Exception):
            self._player.seek(int(ms))

    @Slot(int)
    def seekToCue(self, index: int) -> None:
        project = self._project
        if project is None:
            return
        if self._timeline is None:
            if not self.hasVideo:
                self._set_hint(
                    self.tr("Chưa có bản âm thanh — hãy tạo âm thanh trước khi tua phụ đề.")
                )
                return
            if not 0 <= index < len(project.cues):
                return
            target_ms = int(project.cues[index].start_ms)
            self._set_hint("")
            if index != self._active_cue:
                self._active_cue = index
                self.activeCueChanged.emit()
            if target_ms != self._position_ms:
                self._position_ms = target_ms
                self.positionMsChanged.emit()
            self.videoSeekRequested.emit(target_ms)
            return
        if not 0 <= index < len(project.cues):
            return
        if index >= len(self._timeline.segments):
            return
        segment = self._timeline.segments[index]
        if segment.end_ms <= segment.start_ms:
            return
        self.seek(segment.start_ms)
        if self.hasVideo:
            self.videoSeekRequested.emit(int(project.cues[index].start_ms))

    def _reset_active_span(self) -> None:
        # The cue list itself never changes here — delegates read the
        # highlight from ``activeCue``, so transitions emit no ``cuesChanged``.
        if self._active_cue != -1:
            self._active_cue = -1
            self.activeCueChanged.emit()
        if self._active_char_start != -1 or self._active_char_end != -1:
            self._active_char_start = -1
            self._active_char_end = -1
            self.activeSpanChanged.emit()

    def _update_active_span(self) -> None:
        project = self._project
        if project is None or self._timeline is None:
            self._reset_active_span()
            return
        span_index = locate_segment(self._timeline, self._position_ms)
        if span_index < 0 or span_index >= len(project.cues):
            self._reset_active_span()
            return
        segment = self._timeline.segments[span_index]
        if (
            segment.char_start < 0
            or segment.end_ms <= segment.start_ms
            or not segment.start_ms <= self._position_ms < segment.end_ms
        ):
            # locate_segment clamps to the nearest segment — a position inside
            # rendered silence between cues means NO cue is active.
            self._reset_active_span()
            return
        fraction = (self._position_ms - segment.start_ms) / (segment.end_ms - segment.start_ms)
        fraction = min(1.0, max(0.0, fraction))
        char_index = round(segment.char_start + fraction * (segment.char_end - segment.char_start))
        word_start, word_end = active_word(self._words, char_index, starts=self._word_starts)
        if word_start < 0:
            self._reset_active_span()
            return
        if span_index != self._active_cue:
            self._active_cue = span_index
            self.activeCueChanged.emit()
        if (word_start, word_end) != (self._active_char_start, self._active_char_end):
            self._active_char_start = word_start
            self._active_char_end = word_end
            self.activeSpanChanged.emit()

    # ── export ───────────────────────────────────────────────────────────────

    @Slot(str, result=str)
    def exportTrack(self, dest_dir: str) -> str:  # type: ignore[override]
        """Export ``track.wav`` off-thread; ``exportFinished(path, error)`` lands later."""
        project = self._project
        if project is None or self._refuse_if_busy():
            return ""
        if not self.rendered:
            self._set_error(self.exportBlockedReason or self.tr("Chưa có tệp âm thanh để xuất."))
            return ""
        target = self._export_target(dest_dir, project.title, self._export_extension())
        source = self._store.wav_path(project.id)
        generation = self._start_export(target)

        def work() -> str:
            if generation != self._export_generation:
                return ""  # cancelled while queued: write nothing
            export_audio_file(source, target)
            return str(target)

        def done(path: str) -> None:
            if not self._end_export(generation, target):
                return
            self.exportFinished.emit(path, "")

        def failed(exc: BaseException) -> None:
            if not self._end_export(generation, target):
                return
            self._set_error(self.tr("Không thể xuất tệp âm thanh: {error}").format(error=exc))
            self.exportFinished.emit("", str(exc))

        try:
            self._run_bg(work, done, self, on_error=failed)
        except Exception as exc:  # noqa: BLE001 - a rejected pool must not wedge exporting
            failed(exc)
            return ""
        return str(target)

    @Slot(str, result=str)
    def exportSrt(self, dest_dir: str) -> str:  # type: ignore[override]
        """Export the retimed SRT off-thread; ``exportFinished(path, error)`` lands later.

        Refuses before a render exists — the adjusted cues (and therefore a
        faithful retimed file) only exist once a render lands.
        """
        project = self._project
        if project is None or self._refuse_if_busy():
            return ""
        if not self.rendered:
            self._set_error(self.exportBlockedReason or self.tr("Chưa có phụ đề đã chỉnh để xuất."))
            return ""
        # L4: a legacy render stored no adjusted cues; its cues are the timing.
        cues = project.adjusted or project.cues
        include_speakers = bool(getattr(self._app, "subtitleExportSpeakerLabels", False))
        target = self._export_target(dest_dir, project.title, ".srt")
        generation = self._start_export(target)

        def work() -> str:
            if generation != self._export_generation:
                return ""  # cancelled while queued: write nothing
            export_srt_file(target, cues, include_speakers=include_speakers)
            return str(target)

        def done(path: str) -> None:
            if not self._end_export(generation, target):
                return
            self.exportFinished.emit(path, "")

        def failed(exc: BaseException) -> None:
            if not self._end_export(generation, target):
                return
            self._set_error(self.tr("Không thể xuất tệp phụ đề: {error}").format(error=exc))
            self.exportFinished.emit("", str(exc))

        try:
            self._run_bg(work, done, self, on_error=failed)
        except Exception as exc:  # noqa: BLE001 - a rejected pool must not wedge exporting
            failed(exc)
            return ""
        return str(target)

    @Slot(str, result=str)
    def exportVideo(self, dest_dir: str) -> str:  # type: ignore[override]
        """Mux ``track.wav`` onto ``videoPath`` off-thread; emits ``exportFinished``."""
        project = self._project
        if project is None or self._refuse_if_busy():
            return ""
        if not self.rendered:
            self._set_error(
                self.exportBlockedReason or self.tr("Chưa có tệp âm thanh để ghép video.")
            )
            return ""
        vpath_str = self.videoPath
        if not vpath_str or not Path(vpath_str).is_file():
            self._set_error(self.tr("Chưa chọn tệp video nguồn hợp lệ để ghép."))
            return ""
        self.videoReleaseRequested.emit()
        vpath = Path(vpath_str)
        ext = vpath.suffix.lower() or ".mp4"
        target = self._export_target(dest_dir, f"{project.title}_dubbed", ext)
        source_wav = self._store.wav_path(project.id)
        adjusted_cues = project.adjusted or project.cues
        placed_spans = (
            self._timeline.segments
            if self._timeline is not None and len(self._timeline.segments) == len(project.cues)
            else adjusted_cues
        )
        duck_spans = build_duck_spans(
            project.cues,
            placed_spans,
            offset_ms=int(project.policy.offset_ms),
        )
        mix_mode = self.videoMixMode
        bg_gain = self.videoBgGainDb
        embed_subs = self.embedSubtitles
        embed_mode = self.subtitleEmbedMode
        subtitle_language = self._subtitle_language()
        include_speakers = bool(getattr(self._app, "subtitleExportSpeakerLabels", False))
        proj_dir = self._store.project_dir(project.id)
        generation = self._start_export(target)
        relay = self._export_progress_relay
        self._export_progress = 0.0
        self.exportProgressChanged.emit()

        def cancelled() -> bool:
            """This export's own cancel: a later export never trips it."""
            return generation != self._export_generation

        def report(fraction: float) -> None:
            """Marshal ffmpeg progress through the generation-checked relay."""
            relay.report(generation, float(fraction))

        def work() -> str:
            srt_temp: Path | None = None
            try:
                if cancelled():
                    raise VideoDubCancelled(self.tr("Đã hủy xuất."))
                if embed_subs and adjusted_cues:
                    # Unique per export: an overlapping export must never
                    # mux, or delete, another export's subtitles.
                    srt_temp = proj_dir / f".retimed_mux.{uuid.uuid4().hex}.srt"
                    export_srt_file(srt_temp, adjusted_cues, include_speakers=include_speakers)
                mux_dubbed_video(
                    vpath,
                    source_wav,
                    target,
                    srt_path=srt_temp,
                    mix_mode=mix_mode,
                    bg_gain_db=bg_gain,
                    embed_subtitles=embed_subs,
                    subtitle_mode=embed_mode,
                    subtitle_language=subtitle_language,
                    duck_spans=duck_spans,
                    progress=report,
                    data_dir=self._data_dir,
                    cancel_check=cancelled,
                )
                return str(target)
            finally:
                if srt_temp is not None:
                    with contextlib.suppress(OSError):
                        srt_temp.unlink(missing_ok=True)

        def done(path: str) -> None:
            if not self._end_export(generation, target):
                return
            self.exportFinished.emit(path, "")

        def failed(exc: BaseException) -> None:
            if not self._end_export(generation, target):
                return
            self._set_error(self.tr("Không thể xuất video lồng tiếng: {error}").format(error=exc))
            self.exportFinished.emit("", str(exc))

        try:
            self._run_bg(work, done, self, on_error=failed)
        except Exception as exc:  # noqa: BLE001
            failed(exc)
            return ""
        return str(target)

    def _on_export_progress(self, fraction: float, _text: str = "") -> None:
        """Record export progress on the GUI thread (live export generation only)."""
        value = max(0.0, min(1.0, float(fraction)))
        if abs(value - self._export_progress) < 1e-3:
            return
        self._export_progress = value
        self.exportProgressChanged.emit()

    def _subtitle_language(self) -> str:
        """Language code for the soft subtitle track's metadata.

        Prefers what ASR actually used; ``auto`` means "unknown", which players
        treat as ``und`` anyway, so it is passed through as empty.
        """
        raw = str(getattr(self._app, "asrLanguage", "auto") or "").strip()
        if raw.lower() in ("", "auto", "und"):
            return ""
        return raw

    # ── AI ASR, Diarization, Speaker Mapping & LLM Refinement ────────────────

    def _asr_config(self) -> AsrConfig:
        backend = str(getattr(self._app, "asrBackend", "auto") or "auto")
        model = str(getattr(self._app, "asrModel", "base") or "base")
        lang = str(getattr(self._app, "asrLanguage", "auto") or "auto")
        device = str(getattr(self._app, "asrDevice", "auto") or "auto")
        try:
            threads = max(0, min(64, int(getattr(self._app, "asrThreads", 0) or 0)))
        except (TypeError, ValueError):
            threads = 0
        base_url = str(getattr(self._app, "asrApiBaseUrl", "") or "").strip()
        api_key = str(getattr(self._app, "asrApiKey", "") or "")
        if not base_url:
            api_key = ""
            if backend == "openai_api":
                base_url = str(getattr(self._app, "llmBaseUrl", "") or "").strip()
                if base_url:
                    api_key = str(getattr(self._app, "llmApiKey", "") or "")
        return AsrConfig(
            backend=backend,
            model=model,
            language=lang,
            api_base_url=base_url,
            api_key=api_key,
            api_model=str(getattr(self._app, "asrApiModel", "") or ""),
            device=device,
            # 0 = automatic: the host default (FR-3.7), resolved here so the
            # pipeline's thread split starts from the same budget.
            threads=threads or _auto_asr_threads(),
            # FR-3.4: auto mode uploads only on the user's explicit opt-in.
            cloud_fallback=bool(getattr(self._app, "asrCloudFallback", False)),
        )

    def _diarization_config(self) -> DiarizationConfig:
        backend = str(getattr(self._app, "diarizationBackend", "auto") or "auto")
        model = str(
            getattr(self._app, "diarizationModel", "nemotron-3-diarization-q8_0")
            or "nemotron-3-diarization-q8_0"
        )
        try:
            max_spk = int(getattr(self._app, "diarizationMaxSpeakers", 0) or 0)
        except (TypeError, ValueError):
            max_spk = 0
        try:
            threads = int(getattr(self._app, "diarizationThreads", 0) or 0)
        except (TypeError, ValueError):
            threads = 0
        device = str(getattr(self._app, "diarizationDevice", "auto") or "auto")
        return DiarizationConfig(
            backend=backend,
            max_speakers=max_spk,
            model=model,
            device=device,
            threads=threads,
        )

    def _llm_config(self, task: str = "refine_asr") -> LlmConfig:
        base_url = str(
            getattr(self._app, "llmBaseUrl", "http://localhost:11434/v1")
            or "http://localhost:11434/v1"
        )
        api_key = str(getattr(self._app, "llmApiKey", "") or "")
        override = {
            "refine_asr": "llmModelRefine",
            "translate_dub": "llmModelTranslate",
            "fit_timing": "llmModelFit",
        }.get(task, "")
        model = str(
            getattr(self._app, override, "")
            or getattr(self._app, "llmModel", "qwen2.5:7b")
            or "qwen2.5:7b"
        )
        return LlmConfig(
            base_url=base_url,
            api_key=api_key,
            model=model,
            concurrency=int(getattr(self._app, "llmConcurrency", 0)),
            timeout_s=float(getattr(self._app, "llmTimeoutS", 120)),
            batch_size=int(getattr(self._app, "llmBatchSize", 25)),
        )

    def _set_ai_state(self, busy: bool, stage_text: str = "", progress: float = 0.0) -> None:
        busy_changed = (busy != self._ai_busy) or (stage_text != self._ai_stage_text)
        prog_changed = abs(progress - self._ai_progress) > 1e-4
        self._ai_busy = busy
        self._ai_stage_text = stage_text
        self._ai_progress = progress
        if busy_changed:
            self.aiBusyChanged.emit()
        if prog_changed:
            self.aiProgressChanged.emit()

    def _on_ai_progress(self, progress: float, stage_text: str) -> None:
        """GUI-side end of ``_ai_progress_relay`` (live generation only)."""
        self._set_ai_state(True, stage_text or self._ai_stage_text, progress)

    def _begin_ai_op(self, stage_text: str, progress: float) -> int:
        """Start an AI op on the GUI thread and return its generation.

        The worker reports progress only through
        ``self._ai_progress_relay.report(gen, …)`` — never ``_set_ai_state``
        (FR-1.2) — and every delivery compares ``gen`` with
        ``self._ai_generation``.
        """
        self._ai_generation += 1
        gen = self._ai_generation
        self._ai_cancel_flag = False
        self._set_error("")
        self._set_ai_state(True, stage_text, progress)
        # Seeds the relay's high-water mark: a worker's first, smaller report
        # (e.g. ASR's own 0.05) never moves the bar back.
        self._ai_progress_relay.report(gen, progress, stage_text)
        return gen

    def _active_project_id(self) -> str:
        return self._project.id if self._project is not None else ""

    def _ai_delivery_ok(self, gen: int, project_id: str) -> bool:
        """True when an AI op's result may apply (FR-1.4).

        A newer generation (cancel, project switch, another op) drops it
        silently. A different active project drops it too, and releases the
        busy state the op still held.
        """
        if gen != self._ai_generation:
            return False
        if self._active_project_id() != project_id:
            self._set_ai_state(False, "", 0.0)
            return False
        return True

    @Slot()
    def cancelAiTask(self) -> None:
        """Cancel an in-flight ASR, diarization, or LLM refinement task."""
        self._ai_cancel_flag = True
        self._ai_generation += 1
        if self._ai_busy:
            self._set_ai_state(False, "", 0.0)
            self._apply_deferred_invalidation()

    @Slot(bool, result=bool)
    @Slot(result=bool)
    def transcribeVideo(self, with_diarization: bool = True) -> bool:  # type: ignore[override]
        """Run Whisper ASR (and optional speaker diarization) on ``videoPath`` off-thread."""
        vpath_str = self.videoPath
        if not vpath_str or not Path(vpath_str).is_file():
            self._set_error(self.tr("Chưa có tệp video để nhận diện phụ đề."))
            return False
        if self._refuse_if_busy():
            return False
        self._set_hint("")
        # FR-1.6: a re-run overwrites the managed SRT — never silently discard
        # a live render or cue edits the user made on top of it.
        self._stage_invalidation(
            "asr",
            self.tr("Nhận diện lại phụ đề"),
            lambda: self._transcribe_video_now(with_diarization),
            when=self.rendered or self._cues_dirty,
            defer_stale=True,
        )
        return True

    def _transcribe_video_now(self, with_diarization: bool) -> None:
        if self._refuse_if_busy():  # an owner started while confirmation was pending
            return
        vpath_str = self.videoPath
        if not vpath_str or not Path(vpath_str).is_file():
            self._set_error(self.tr("Chưa có tệp video để nhận diện phụ đề."))
            return
        vpath = Path(vpath_str)
        asr_cfg = self._asr_config()
        diar_cfg = self._diarization_config() if with_diarization else None
        # Why the effective backend differs from the chosen one (3.3), first.
        backend_note = str(getattr(self._app, "asrBackendNote", "") or "").strip()
        asr_text = self.tr("Đang nhận diện giọng nói (ASR)…")
        # The pipeline names its two stages in Vietnamese; show them translated.
        stage_text = {ASR_TEXT: asr_text, DIAR_TEXT: self.tr("Đang phân tách người nói…")}
        # So are its diarization notes.
        note_text = {
            DIAR_CANCELLED_NOTE: self.tr("Đã hủy phân tách người nói; phụ đề vẫn được giữ nguyên."),
            DIAR_FAILED_NOTE: self.tr("Không phân tách được người nói: {error}"),
            NEMOTRON_UNAVAILABLE_NOTE: self.tr("Không dùng được mô hình Nemotron-3: {error}"),
            ACOUSTIC_FALLBACK_NOTE: self.tr(
                "Nhãn người nói được tạo bằng phương pháp dự phòng (âm học), "
                "độ chính xác thấp hơn mô hình Nemotron-3."
            ),
        }
        gen = self._begin_ai_op(asr_text, 0.05)
        project_id = self._active_project_id()
        relay = self._ai_progress_relay
        if not self._asr_idle_timer.isActive() and QCoreApplication.instance() is not None:
            self._asr_idle_timer.start()

        def work() -> tuple[list[Cue], str]:
            # FR-4.1/4.2: one pipeline prepares the 16 kHz audio once for ASR
            # and speaker turns, splits segments at turn changes and labels
            # the cues. A labelling failure is a note on the kept ASR cues.
            # Worker thread: progress only hops through the relay (FR-1.2).
            res = run_transcription(
                vpath,
                asr_cfg,
                diar_cfg,
                work_dir=self._media_cache_dir(vpath),
                data_dir=self._data_dir,
                parallel=_TRANSCRIBE_PARALLEL,
                progress=lambda p, t: relay.report(gen, p, stage_text.get(t, t) or asr_text),
                cancel_check=lambda: self._ai_cancel_flag or gen != self._ai_generation,
            )
            notes = [_localize_note(note, note_text) for note in (backend_note, *res.notes) if note]
            _mark_media_used(self._media_cache_dir(vpath))  # FR-6.3 LRU stamp
            return list(res.cues), "\n".join(notes)

        def done(res: tuple[list[Cue], str]) -> None:
            if not self._ai_delivery_ok(gen, project_id):
                return
            cues, warn = res
            self._set_ai_state(False, "", 1.0)
            if not cues:
                self._set_error(self.tr("Không nhận diện được phụ đề nào trong video này."))
                self._apply_deferred_invalidation()
                return
            srt_target = self._managed_srt_path(vpath)
            with contextlib.suppress(OSError, SubtitleProjectError):
                export_srt_file(srt_target, cues, include_speakers=True)
            self._activate_cues_project(
                srt_target,
                cues,
                video_path=str(vpath),
                title=vpath.stem,
                already_refined=True,
            )
            if self.renderStale:
                self._stale_reason = "asr"
                self.staleChanged.emit()
            if warn:
                self._set_warning(warn)
            self._sweep_media_cache()  # FR-6.3: after ASR, sparing this video's entry

        def failed(exc: BaseException) -> None:
            if gen != self._ai_generation:
                return
            self._set_ai_state(False, "", 0.0)
            if not isinstance(exc, AsrCancelled):
                self._set_error(str(exc))
            self._apply_deferred_invalidation()

        try:
            self._run_bg(work, done, self, on_error=failed)
        except Exception as exc:  # noqa: BLE001
            failed(exc)

    @Slot(result=bool)
    def runDiarization(self) -> bool:  # type: ignore[override]
        """Run speaker diarization on the loaded project's video or rendered track."""
        project = self._project
        if project is None or self._refuse_if_busy():
            return False
        media = self.videoPath
        if not media or not Path(media).is_file():
            self._set_error(self.tr("Cần đính kèm tệp video gốc trước khi phân tách người nói."))
            return False
        self._set_hint("")
        self._stage_invalidation(
            "diarization",
            self.tr("Phân tách người nói"),
            self._run_diarization_now,
            defer_stale=True,
        )
        return True

    def _run_diarization_now(self) -> None:
        project = self._project
        if project is None or self._refuse_if_busy():
            return
        media = self.videoPath
        if not media or not Path(media).is_file():
            self._set_error(self.tr("Cần đính kèm tệp video gốc trước khi phân tách người nói."))
            return

        diar_cfg = self._diarization_config()
        cues_in = project.cues
        diar_text = self.tr("Đang phân tách người nói…")
        gen = self._begin_ai_op(diar_text, 0.1)
        project_id = project.id
        relay = self._ai_progress_relay

        def report_diar(progress: float) -> None:  # worker thread (FR-1.2)
            relay.report(gen, 0.1 + 0.9 * progress, diar_text)

        def work() -> tuple[list[Cue], str]:
            notes: list[str] = []
            tagged = diarize_cues(
                media,
                cues_in,
                diar_cfg,
                work_dir=self._media_cache_dir(Path(media)),
                data_dir=self._data_dir,
                progress_cb=report_diar,
                cancel_check=lambda: self._ai_cancel_flag or gen != self._ai_generation,
                notes=notes,
            )
            # Re-diarizing used to renumber speakers from scratch and silently
            # move cloned voices; keep the project's existing label identity.
            tagged = remap_speakers_to_previous(cues_in, tagged)
            return tagged, "\n".join(notes)

        def done(res: tuple[list[Cue], str]) -> None:
            if not self._ai_delivery_ok(gen, project_id):
                return
            tagged, warn = res
            self._set_ai_state(False, "", 1.0)
            self._update_project_cues(tagged)
            if self.renderStale:
                self._stale_reason = "diarization"
                self.staleChanged.emit()
            if warn:
                self._set_warning(warn)
            else:
                self._set_error("")
            self._apply_deferred_invalidation()

        def failed(exc: BaseException) -> None:
            if gen != self._ai_generation:
                return
            self._set_ai_state(False, "", 0.0)
            if not isinstance(exc, DiarizationCancelled):
                self._set_error(str(exc))
            self._apply_deferred_invalidation()

        try:
            self._run_bg(work, done, self, on_error=failed)
        except Exception as exc:  # noqa: BLE001
            failed(exc)

    @Slot(str, str, result=bool)
    def setSpeakerVoice(self, speaker: str, voice_key: str) -> bool:  # type: ignore[override]
        """Assign ``voice_key`` to ``speaker`` in ``project.speaker_voices``.

        FR-1.1: re-voicing a speaker a cue uses outdates a live render, so it
        goes through the staged-invalidation prompt like any input edit. A
        speaker no cue uses changes no audio and applies at once.
        """
        spk = (speaker or "").strip()
        project = self._project
        if project is None or not spk or self._refuse_if_busy():
            return False
        voices = dict(project.speaker_voices)
        vkey = (voice_key or "").strip()
        if vkey:
            voices[spk] = vkey
        else:
            voices.pop(spk, None)
        outdates = _voiced_speakers(replace(project, speaker_voices=voices)) != (
            _voiced_speakers(project)
        )
        self._stage_invalidation(
            "speaker_voice",
            self.tr("Đổi giọng người nói"),
            lambda: self._apply_speaker_voice(spk, voice_key),
            (self.speakersChanged,),
            when=outdates and not self._can_apply_now(),
        )
        return True

    def _apply_speaker_voice(self, speaker: str, voice_key: str) -> None:
        project = self._project
        if project is None:
            return
        was_rendered = self.rendered
        updated_map = dict(project.speaker_voices)
        vkey = (voice_key or "").strip()
        if vkey:
            updated_map[speaker] = vkey
        else:
            updated_map.pop(speaker, None)
        # Preserve stored render metadata (render_id, fingerprint, stats,
        # adjusted cues, cue_rates) by patching only speaker_voices onto the
        # persisted project; staleness follows naturally from fingerprint checks.
        with self._store_lock, contextlib.suppress(SubtitleProjectError):
            stored = self._store.load(project.id)
            self._store.save(
                replace(stored if stored is not None else project, speaker_voices=updated_map)
            )
        self._project = replace(project, speaker_voices=updated_map)
        self._rebuild_for_policy()
        self._emit_cues()
        self.speakersChanged.emit()
        if was_rendered != self.rendered:
            self._projects_changed()

    def _store_enrolled_voice(self, project_id: str, speaker: str, voice_key: str) -> None:
        """Give ``speaker`` its freshly enrolled voice in the project that cloned it.

        FR-1.4: enrollment completes asynchronously, after the clone op ended
        — another project may be open, or a render/AI op running, by then.
        This finishes an op rather than starting one, so the busy owners do
        not gate it (nor does the invalidation prompt: the user asked for the
        voice). A project that is not open, or is rendering, is updated on
        disk; a render's commit then merges onto it (FR-1.6).
        """
        active = self._active_project_id() == project_id
        if active and not self._rendering:
            was_rendered = self.rendered
            self._apply_speaker_voice(speaker, voice_key)
            if was_rendered and not self.rendered:
                self._stale_reason = "speaker_voice"
                self.staleChanged.emit()
            return
        try:
            with self._store_lock:
                stored = self._store.load(project_id)
                if stored is None:
                    return  # removed meanwhile
                voices = {**stored.speaker_voices, speaker: voice_key}
                updated = replace(stored, speaker_voices=voices)
                if _voiced_speakers(updated) != _voiced_speakers(stored):
                    # Rebuilt (not patched) so the fingerprint covers the new
                    # voice and the old render is no longer adopted as current.
                    updated = build_project(
                        stored.source_path,
                        stored.cues,
                        stored.policy,
                        sample_rate=stored.sample_rate,
                        voice_key=stored.voice_key,
                        title=stored.title,
                        created_at=stored.created_at,
                        context=stored.context,
                        video_path=stored.video_path,
                        speaker_voices=voices,
                        video_mix_mode=stored.video_mix_mode,
                        video_bg_gain_db=stored.video_bg_gain_db,
                        embed_subtitles=stored.embed_subtitles,
                        subtitle_embed_mode=stored.subtitle_embed_mode,
                        project_id=stored.id,
                        llm_glossary=stored.llm_glossary,
                    )
                self._store.save(updated)
        except SubtitleProjectError as exc:
            self._set_error(str(exc))
            return
        if active and self._project is not None:
            # Mid-render: the cue rows show the voice now; the render's
            # finish keeps it and reports the track outdated.
            self._project = replace(
                self._project, speaker_voices={**self._project.speaker_voices, speaker: voice_key}
            )
            self._emit_cues()
            self.speakersChanged.emit()
        self._projects_changed()  # the row's rendered flag

    @Slot(int, str, str, result=bool)
    @Slot(int, str, result=bool)
    def updateCue(self, index: int, text: str, speaker: str | None = None) -> bool:
        """Update one cue's ``text`` (and optionally ``speaker``) in place."""
        project = self._project
        if project is None or self._refuse_if_busy():
            return False
        idx = int(index)
        if not (0 <= idx < len(project.cues)):
            return False
        cleaned = clean_cue_text(text or "")
        if not cleaned:
            self._set_error(self.tr("Nội dung phụ đề không được để trống."))
            return False
        orig = project.cues[idx]
        new_spk = orig.speaker if speaker is None else str(speaker).strip()
        cues_list = list(project.cues)
        cues_list[idx] = replace(orig, text=cleaned, speaker=new_spk)

        def apply() -> None:
            self._set_error("")
            self._update_project_cues(cues_list)

        self._stage_invalidation("cue_edit", self.tr("Sửa phụ đề"), apply)
        return True

    def _speaker_ref_path(self, project_id: str, speaker: str) -> Path:
        return self._store.project_dir(project_id) / f"ref_{sanitize_filename(speaker)}.wav"

    @staticmethod
    def _speaker_ref_key(media: str, cues: Sequence[Cue], speaker: str) -> str:
        """Cache key of ``speaker``'s reference clip (FR-1.3).

        The bounds the extractor would choose now plus the source's stat: a
        cue/speaker edit that moves the chosen clip, or a replaced video,
        makes a cached ``ref_<speaker>.wav`` stale. ``""`` when no clip can be
        chosen (the extraction then reports why).

        The extractor scores candidates on audio (FR-4.4), against every
        speaker's cues, so the cue-only bounds alone can miss a change. A
        digest of every cue's timing and speaker covers it. It runs on the
        GUI thread, so it stays audio-free: no file is read but a stat.
        """
        chosen = select_speaker_reference_clip(cues, speaker)
        if chosen is None:
            return ""
        try:
            source = Path(media).resolve()
            stat = source.stat()
        except OSError:
            return ""
        layout = hashlib.sha256(
            "\n".join(f"{c.start_ms},{c.end_ms},{c.speaker}" for c in cues).encode("utf-8")
        ).hexdigest()[:16]
        return f"{chosen[0]}-{chosen[1]}|{layout}|{source}|{stat.st_size}|{stat.st_mtime_ns}"

    def _extract_speaker_ref(
        self,
        media: str,
        cues: Sequence[Cue],
        speaker: str,
        ref_out: Path,
        key: str,
        cancel_check: Callable[[], bool],
    ) -> tuple[Path, str]:
        """Worker thread: (re-)extract the reference clip, then record its key.

        FR-4.4: a video's candidates are scored on the media cache's shared
        ``source_16k.wav`` (ASR's, or converted once here). ``cancel_check``
        stops that conversion when the op that asked is superseded.
        """
        key_path = _speaker_ref_key_path(ref_out)
        with contextlib.suppress(OSError):
            key_path.unlink(missing_ok=True)  # a half-written clip is never reused
        # A private temp file renamed over the clip once complete: two
        # extractions in flight (a double-click, an audition during a clone)
        # never write one file.
        partial = ref_out.with_name(f"{ref_out.stem}.{uuid.uuid4().hex[:8]}.tmp.wav")
        try:
            _, transcript = extract_speaker_reference_wav(
                media,
                cues,
                speaker,
                partial,
                data_dir=self._data_dir,
                work_dir=self._media_cache_dir(Path(media)),
                cancel_check=cancel_check,
            )
            _replace_retrying(partial, ref_out)
        finally:
            with contextlib.suppress(OSError):
                partial.unlink(missing_ok=True)
        if key:
            with contextlib.suppress(OSError):
                key_path.write_text(key, encoding="utf-8")
        return ref_out, transcript

    @Slot(str, result=bool)
    def playSpeakerSample(self, speaker: str) -> bool:
        """Extract (or reuse) a short reference clip for ``speaker`` and audition it.

        Returns False when nothing could be started (no source, or the player
        refused the cached clip); otherwise the extraction runs off-thread.
        """
        project = self._project
        spk = (speaker or "").strip()
        vpath = self.videoPath
        if project is None or not spk or not vpath or not Path(vpath).is_file():
            self._set_error(self.tr("Cần video nguồn để nghe mẫu giọng của người nói."))
            return False
        ref_out = self._speaker_ref_path(project.id, spk)
        key = self._speaker_ref_key(vpath, project.cues, spk)
        self._set_error("")
        # FR-1.3: the audition's own generation — it used to bump the shared
        # _ai_generation and so dropped a running AI op's result (L6b).
        self._sample_generation += 1
        gen = self._sample_generation
        if _speaker_ref_is_current(ref_out, key):
            return self._play_file(ref_out)
        # Release QMediaPlayer's handle before replacing ref_<speaker>.wav on Windows.
        self._stop_playback()
        project_id = project.id
        cues = project.cues

        def work() -> Path:
            # ffmpeg extraction used to block the GUI thread on first audition.
            self._extract_speaker_ref(
                vpath, cues, spk, ref_out, key, lambda: gen != self._sample_generation
            )
            return ref_out

        def done(path: Path) -> None:
            if gen != self._sample_generation:
                return
            if self._project is None or self._project.id != project_id:
                return
            self._play_file(path)

        def failed(exc: BaseException) -> None:
            if gen != self._sample_generation:
                return
            if self._project is None or self._project.id != project_id:
                return
            if isinstance(exc, DiarizationCancelled):
                return
            self._set_error(str(exc))

        try:
            self._run_bg(work, done, self, on_error=failed)
        except Exception as exc:  # noqa: BLE001 - a rejected pool must not wedge playback
            failed(exc)
            return False
        return True

    @Slot(str, str, result=bool)
    @Slot(str, result=bool)
    def cloneSpeakerFromVideo(self, speaker: str, clone_name: str = "") -> bool:  # type: ignore[override]
        """Extract reference clip for ``speaker`` from ``videoPath`` and enroll a cloned voice."""
        project = self._project
        spk = (speaker or "").strip()
        vpath = self.videoPath
        if project is None or not spk or not vpath or not Path(vpath).is_file():
            self._set_error(self.tr("Cần video nguồn và phân tách người nói để lấy mẫu giọng."))
            return False
        if getattr(self._app, "supportsCloning", True) is False:
            self._set_error(
                self.tr("Hồ sơ mô hình hiện tại không hỗ trợ nhân bản giọng nói từ video.")
            )
            return False
        if getattr(self._app, "consentGiven", True) is False:
            self._set_error(
                self.tr(
                    "Vui lòng xác nhận cam kết sử dụng giọng nhân bản "
                    "trong thẻ Nhân bản giọng trước khi lấy mẫu."
                )
            )
            return False
        if self._refuse_if_busy():
            return False

        # Release QMediaPlayer's handle before re-extracting ref_<speaker>.wav on Windows.
        self._stop_playback()
        name = (clone_name or "").strip() or f"{project.title}_{spk}"
        ref_out = self._speaker_ref_path(project.id, spk)
        cues_in = project.cues
        key = self._speaker_ref_key(vpath, cues_in, spk)
        gen = self._begin_ai_op(self.tr("Đang trích xuất mẫu giọng {spk}…").format(spk=spk), 0.2)
        project_id = project.id

        def work() -> tuple[Path, str]:
            # Always re-extracted (the enrollment needs the transcript); the
            # recorded key lets a later audition reuse this clip.
            return self._extract_speaker_ref(
                vpath,
                cues_in,
                spk,
                ref_out,
                key,
                lambda: self._ai_cancel_flag or gen != self._ai_generation,
            )

        def done(res: tuple[Path, str]) -> None:
            if not self._ai_delivery_ok(gen, project_id):
                return
            wav_path, transcript = res
            self._set_ai_state(False, "", 1.0)
            add_voice = getattr(self._app, "addVoice", None)
            denoise = bool(
                getattr(self._app, "activeProfile", "vieneu") in ("vieneu", "vieneu_nano")
                and getattr(self._app, "denoiseRef", True)
            )
            if callable(add_voice):
                try:
                    add_voice(
                        name,
                        str(wav_path),
                        denoise,
                        transcript,
                        # Lands later, maybe after a project switch (FR-1.4).
                        on_enrolled=lambda enrolled_id: self._store_enrolled_voice(
                            project_id, spk, enrolled_id or name
                        ),
                    )
                except TypeError:
                    with contextlib.suppress(Exception):
                        add_voice(name, str(wav_path), denoise, transcript)
                    self._store_enrolled_voice(project_id, spk, name)
                except Exception as exc:  # noqa: BLE001
                    self._set_error(str(exc))
            else:
                self._store_enrolled_voice(project_id, spk, name)
            self._apply_deferred_invalidation()

        def failed(exc: BaseException) -> None:
            if gen != self._ai_generation:
                return
            self._set_ai_state(False, "", 0.0)
            if not isinstance(exc, DiarizationCancelled):
                self._set_error(str(exc))
            self._apply_deferred_invalidation()

        try:
            self._run_bg(work, done, self, on_error=failed)
        except Exception as exc:  # noqa: BLE001
            failed(exc)
            return False
        return True

    @Slot(str, str, result=bool)
    @Slot(str, result=bool)
    @Slot(result=bool)
    def refineWithLlm(self, task: str = "refine_asr", target_language: str = "") -> bool:  # type: ignore[override]
        """Refine project cues with the configured OpenAI-compatible LLM off-thread."""
        project = self._project
        if project is None or self._refuse_if_busy():
            return False
        self._set_hint("")
        self._stage_invalidation(
            "llm",
            self.tr("Tinh chỉnh phụ đề bằng AI"),
            lambda: self._refine_with_llm_now(task, target_language),
            defer_stale=True,
        )
        return True

    def _refine_with_llm_now(self, task: str, target_language: str) -> None:
        project = self._project
        if project is None or self._refuse_if_busy():
            return
        llm_cfg = self._llm_config(task)
        cues_in = project.cues
        glossary = project.llm_glossary
        notes: list[str] = []
        raw_lang = (target_language or "").strip() or str(
            getattr(self._app, "synthesisLanguage", "") or "vi"
        )
        lang = "vi" if raw_lang.lower() == "auto" else raw_lang
        rate_cap = float(project.policy.rate_cap)

        stage_map = {
            "refine_asr": self.tr("Đang làm sạch phụ đề & người nói (LLM)…"),
            "fit_timing": self.tr("Đang rút gọn phụ đề khớp thời gian (LLM)…"),
            "translate_dub": self.tr("Đang dịch phụ đề khớp thời gian (LLM)…"),
        }
        stage_text = stage_map.get(task, stage_map["refine_asr"])
        gen = self._begin_ai_op(stage_text, 0.1)
        project_id = project.id
        relay = self._ai_progress_relay

        def work() -> list[Cue]:
            return refine_cues_with_llm(
                cues_in,
                llm_cfg,
                task=task,
                target_language=lang,
                rate_cap=rate_cap,
                glossary=glossary,
                notes=notes,
                # H2: this ran _set_ai_state on the worker, unchecked — a
                # batch finishing after cancelAiTask() re-latched aiBusy.
                progress_cb=lambda p: relay.report(gen, 0.1 + 0.9 * p, stage_text),
                cancel_check=lambda: self._ai_cancel_flag or gen != self._ai_generation,
            )

        def done(refined: list[Cue]) -> None:
            if not self._ai_delivery_ok(gen, project_id):
                return
            self._set_ai_state(False, "", 1.0)
            self._update_project_cues(refined)
            if self.renderStale:
                self._stale_reason = "llm"
                self.staleChanged.emit()
            if notes:
                self._set_hint(" ".join(notes))
            self._apply_deferred_invalidation()

        def failed(exc: BaseException) -> None:
            if gen != self._ai_generation:
                return
            self._set_ai_state(False, "", 0.0)
            self._set_error(str(exc))
            self._apply_deferred_invalidation()

        try:
            self._run_bg(work, done, self, on_error=failed)
        except Exception as exc:  # noqa: BLE001
            failed(exc)

    def _update_project_cues(self, new_cues: list[Cue] | tuple[Cue, ...]) -> None:
        if self._project is None or not new_cues:
            return
        self._capture_stats()
        self._cues_dirty = True
        self._project = replace(
            self._project,
            cues=tuple(new_cues),
            total_ms=0,
            stats=None,
            adjusted=(),
        )
        self._rebuild_for_policy()
        with self._store_lock, contextlib.suppress(SubtitleProjectError):
            self._store.save(self._project)
        src_path = Path(self._project.source_path)
        with contextlib.suppress(OSError, SubtitleProjectError):
            if src_path.parent.resolve() == self._store.root.resolve():
                export_srt_file(src_path, self._project.cues, include_speakers=True)
        self._emit_cues()
        self.speakersChanged.emit()
        self._projects_changed()

    def _start_export(self, target: Path) -> int:
        """Latch ``_exporting`` for a new export generation reserving ``target``."""
        self._export_generation += 1
        self._latched_export = self._export_generation
        self._export_targets.add(target)
        self._exporting = True
        self.exportingChanged.emit()
        return self._export_generation

    def _end_export(self, generation: int, target: Path) -> bool:
        """Release ``generation``'s export; False when it was cancelled.

        A cancelled export's file is removed if it landed anyway (FR-1.7).
        Its latch is released only while it still holds it: a clear keeps it
        latched until this callback, while an explicit cancel released it
        already and a newer export may hold it now.
        """
        self._export_targets.discard(target)
        if generation != self._export_generation:
            with contextlib.suppress(OSError):
                target.unlink(missing_ok=True)
            if self._exporting and self._latched_export == generation:
                self._exporting = False
                self._export_progress = 0.0
                self.exportingChanged.emit()
                self.exportProgressChanged.emit()
            return False
        self._exporting = False
        self._export_progress = 0.0
        self.exportingChanged.emit()
        self.exportProgressChanged.emit()
        return True

    def _export_extension(self) -> str:
        fmt = str(getattr(self._app, "exportFormat", "wav") or "wav").lower()
        return ".mp3" if fmt == "mp3" else ".wav"

    def _export_target(self, dest_dir: str, stem: str, extension: str) -> Path:
        base = str(dest_dir or "").strip()
        directory = normalize_local_path(base) if base else Path.home() / "Music" / "VieNeuTTS"
        with contextlib.suppress(OSError):
            directory.mkdir(parents=True, exist_ok=True)
        safe = sanitize_filename(stem, fallback="subtitles")
        candidate = directory / f"{safe}{extension}"
        suffix = 2
        # A name an export in flight reserved is taken too (FR-1.7): its file
        # lands only when that export finishes.
        while candidate.exists() or candidate in self._export_targets:
            candidate = directory / f"{safe}_{suffix}{extension}"
            suffix += 1
        return candidate

    # ── lifecycle ────────────────────────────────────────────────────────────

    @Slot()
    def clear(self) -> None:
        self._clear_workspace()
        self._projects_changed()  # no row is active any more (FR-1.9)

    def _clear_workspace(self, *, release_video: bool = True) -> None:
        if release_video:
            self.videoReleaseRequested.emit()
        self._stop_render()
        self._stop_playback()
        self.cancelAiTask()
        self._discard_pending()
        self._reset_staleness()
        self._cues_dirty = False
        # Cancel any in-flight export (its callback is void, its ffmpeg
        # stops); the latch itself stays held until that stale callback
        # lands, so a new export cannot race the old one's target.
        self._export_generation += 1
        self._sample_generation += 1
        self._bounds_generation += 1
        self._pending_video_path = ""
        self._project = None
        self._timeline = None
        self._words = []
        self._word_starts = []
        self._active_cue = -1
        self._active_char_start = -1
        self._active_char_end = -1
        self._position_ms = 0
        self._error_text = ""
        self.errorTextChanged.emit()
        self._set_hint("")
        self.loadedChanged.emit()
        self.titleChanged.emit()
        self.sourcePathChanged.emit()
        self.videoChanged.emit()
        self.speakersChanged.emit()
        self._emit_cues()
        self.renderedChanged.emit()
        self.durationChanged.emit()
        self.statsChanged.emit()

    @Slot()
    def _release_idle_asr_models(self) -> None:
        """Idle tick (FR-3.7): release an unused Whisper model off the GUI thread."""

        def work() -> bool:
            return release_idle_asr_models()

        def ignore(_released: bool) -> None:
            return None

        def report(exc: BaseException) -> None:
            logger.warning("releasing the idle Whisper model failed: %s", exc)

        with contextlib.suppress(Exception):  # a rejected pool skips one tick
            self._run_bg(work, ignore, self, on_error=report)

    @Slot()
    def shutdown(self) -> None:
        """App quit (FR-1.5 / M4): stop every owner, then reap native children."""
        self.videoReleaseRequested.emit()
        self._stop_render()
        self._stop_playback()
        self.cancelAiTask()
        # A running export's callback is void and its ffmpeg told to stop.
        self._export_generation += 1
        # Late speaker samples, speech bounds, project scans and overrun probes are void too.
        self._sample_generation += 1
        self._bounds_generation += 1
        self._projects_generation += 1
        self._overrun_probe = None
        # Queued placements are already no-ops; let the abort run (bounded).
        self._units_exec.flush()
        # FR-3.7: free the Whisper model now (a run still using it keeps its
        # own reference), and stop offering idle releases.
        self._asr_idle_timer.stop()
        with contextlib.suppress(Exception):
            release_asr_models()
        # whisper-cli / audiocpp_cli / ffmpeg / ffprobe children used to
        # outlive the app: terminate → bounded wait → kill whatever is left.
        terminate_children()
