"""Offscreen Text-tab smoke suite (FR-3.2, AC-1).

Drives the real GUI assembly — create_app + Main.qml + CreateTab.qml
(Tạo giọng đọc; formerly TextTab/ParagraphTab) — under
``QT_QPA_PLATFORM=offscreen`` with a fake controller and
fake playback injected through ``create_app`` factories (NO model load, NO
QtMultimedia). Each test group runs its scenarios in ONE subprocess (one QGuiApplication
per process; see conductor/patterns.md) and prints a ``RESULT:``-prefixed
JSON line these tests assert on — the same driver pattern as
``test_ui_shell.py``.

Fake-controller QML surface (mirrors AppController): voices, busy, progress,
errorText, hasAudio, lastExportPath, defaultVoice, outputDir, temperature +
cancelled signal + generate/cancel/exportWav slots, plus importDocument
(the create page's import seam — see below). exportWav writes a REAL
tiny WAV via ``write_wav_file`` so the export flows' ``wav_exists``
assertions are exercised for real.

The QML ``FileDialog`` (exportButton → Save As) is authored but deliberately
NOT exercised here: native save dialogs are unreliable headless, so export
coverage goes through quickExportButton (default-dir export). Do not "fix"
the tests by opening the dialog offscreen.

Paragraph/File tab (FR-3.3) — ``para_*`` scenarios: StackLayout instantiates
every tab, so shared objectNames (voicePicker, generateButton, ...) exist
TWICE in the window; paragraph lookups are scoped to the ``createTab``
subtree and the mode is activated via ``bridge.setCreateMode("document")`` +
``bridge.setCurrentTab("create")`` before click-driven assertions. Import seam: the QML calls
``controller.importDocument(path)`` and expects extracted text back — the
REAL AppController does not expose that slot yet (documented gap for the
integration task; the fake implements it, and QML guards with ``typeof`` so
the shipped UI shows an error label instead of crashing). The native import
dialog is authored but not opened headless (same policy as the export
dialog); ``para_import`` drives the QML-side ``importPath(path)`` — the
dialog's onAccepted entry point — via ``QMetaObject.invokeMethod`` on the
``createTab`` item (QML function arguments are QVariant-typed in the
metaobject, hence ``Q_ARG("QVariant", ...)``).

Cloning tab (FR-3.4) — ``clone_*`` scenarios: the fake controller grows the
consent/voice-op surface (consentGiven + acknowledgeConsent, previewPath,
addVoice/removeVoice/denoisePreview; ``voices`` switches from constant to
NOTIFY so catalog updates re-render QML — addVoice appends to the cloned
group and emits voicesChanged like the real async completion). Lookups are
scoped to the ``cloningTab`` subtree and the flow is activated via
``bridge.setVoicesView("clone")`` + ``bridge.setCurrentTab("voices")``. The
consent gate asserts the cloning panel stays hidden until
acknowledgeConsent() flips consentGiven. The clip
dialog's onAccepted seam is ``selectClip(path)`` — the same QMetaObject
idiom as ``importPath`` (native dialogs stay closed headless).

Text tab streaming (FR-4.3/FR-4.5) — ``stream_*`` scenarios:
* ``stream_bindings`` keeps the FakeController surface but adds the
  streaming API (generateStream slot + streamActive/streamLevel NOTIFY
  properties). Flipping the properties programmatically proves the
  WaveformIndicator bindings pick them up via ``.property()`` reads;
  ``slot_hits`` records WHICH submit slot ran so the generate→stream switch
  is pinned exactly.
* ``stream_cancel`` (run inside the ``stream_group`` window together with
  ``stream_error_recover`` and ``para_import_oversize``) swaps the
  FakeController for the REAL AppController over a fake at the SDK layer (generator ``infer_stream``
  per spike §0) and a REAL StreamPlaybackController whose audio seam is
  faked (StreamPlaybackController's own duck-typed sink contract — zero
  QtMultimedia). This drives the whole stack: QML click → generateStream →
  InferenceWorker thread → chunk_ready → transport + chunk peak → QML
  envelope. Offscreen polling records the streamActive true→false cycle
  and the indicator's visibility DURING the session.

Paragraph/File tab streaming + oversize import (FR-4.4/FR-4.5/FR-4.6b,
AC-2) — ``para_stream_*`` / ``para_import_oversize``: the same contracts
scoped to the ``createTab`` subtree. ``para_stream_bindings`` proves
this tab hosts the shared WaveformIndicator and submits through
generateStream (slot_hits); ``para_stream_e2e`` / ``para_stream_cancel``
run the REAL-controller harness with paragraph fixtures — cancel asserts
BOTH stop paths (busy/streamActive settled AND the sink back to
StoppedState via a captured fake-sink reference). The cancel toast is
page-level on createTab (shared by every mode).
``para_import_oversize`` imports a genuinely oversized .txt fixture
through the REAL AppController.importDocument and asserts the errorBanner
notice shows the IMPORT_CHAR_LIMIT refusal verbatim.

SRT subtitle surface — ``srt_surface``: a FakeSubtitle (recording stand-in
for SubtitleController) is injected via ``subtitle_factory`` and the tab is
switched to ``"subtitles"``. The scenario pins the ``subtitleController`` context
property — SubtitleCard inherits AppCard's ``subtitle`` header string, so the
old ``subtitle`` name would bind the string and leave ``loaded`` false. It
also drives activeCue follow-scroll and the Escape route
(``cancelRender`` while an SRT render runs, ``controller.cancel`` for a
regular busy job).

Scenario groups (speed): every smoke scenario costs ~1 s of real QML
instantiation, so scenarios that need the same fake-controller window run
back-to-back in ONE window under a group name (``text_group``,
``para_group``, ``clone_group``, ``settings_group``, ``stream_group``,
``ab_group_a`` / ``ab_group_b``). Each member still stores its own
``results[<name>]`` entry, and the group bodies reset the fake state they
dirty (see the join lines) so a member never inherits another's leftovers.
The full Text-tab stream cycle (the old ``stream_e2e``) is the first half of
``stream_cross_tab``.

Cross-tab lifecycle + error recovery — ``stream_cross_tab`` /
``stream_error_recover``: TWO sessions through ONE real controller + shell
instance. ``stream_cross_tab`` completes a Text-tab stream, then streams on
the Paragraph/File tab of the SAME window: streamActive cycles
false→true→false per tab, waveform visibility cycles, and tab 2's indicator
starts FRESH (a new session resets streamLevel to 0 before the first chunk,
so tab 1's final peak never leaks into tab 2's envelope). Hidden-subtree
historyCount reads are unreliable mid-session (StackLayout-deferred binding
side effects) — that reset is asserted post-session instead.
``stream_error_recover`` fails ONE mid-stream request at the fake SDK layer:
the generic error banner shows WITHOUT models-missing and without the cancel
toast, the sink hard-stops; a subsequent successful generation on the same
controller fully recovers (fresh session, error cleared, busy/streaming
reset, audio exportable).

Consolidation and coverage (Phase 6 Task 6.4) — the groups above are the
consolidated surface families, one subprocess each: text/paragraph/subtitle,
cloning/studio, settings/engine-profiles/capability-bindings, stream
lifecycle, audiobook. Every objectName the capability work introduced is
asserted somewhere in this suite, through the scenario's ``required`` set or
a named lookup. Three kinds are deliberately NOT asserted, and adding an
assertion for them is a mistake, not a fix:

* native dialogs (``qwenRuntimeImportDialog``, ``qwenModelPackDialog``,
  ``exportDialog``, ``offlinePackDialog``…) — they stay closed offscreen, so
  the contract is the QML seam behind their ``onAccepted`` plus the button's
  enabled state;
* dynamic per-key names (``qwenModel*_<key>``, ``qwenDeviceChip_<key>``) —
  reached through helpers like ``row_item(name, key)``, so only the prefix
  literal appears here;
* elements whose only contract is style (``qwenModelStateBadge_<key>``, the
  pill's colour) — the state WORD is asserted through its inner
  ``qwenModelStateLabel_<key>``.
"""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.smoke

DRIVER = textwrap.dedent(
    """\
    import faulthandler
    import gc
    import json
    import sys
    from pathlib import Path

    import numpy as np
    from vienetts_app.ui.bg_ops import run_sync
    from vienetts_app.ui.chapter_persist import SyncPersistExecutor
    from PySide6.QtCore import (
        Q_ARG,
        Q_RETURN_ARG,
        QCoreApplication,
        QEvent,
        Property,
        QObject,
        QMetaObject,
        QPointF,
        QThread,
        Qt,
        QUrl,
        Signal,
        Slot,
        qInstallMessageHandler,
    )
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtQuick import QQuickItem

    from vienetts_app.app import create_app, wait_for_tabs
    from vienetts_app.core.audio import encode_wav_bytes, write_wav_file
    from vienetts_app.core.text_metrics import count_words, estimate_duration_seconds
    from vienetts_app.ui.batch_controller import ITEM_ROLES
    from vienetts_app.ui.bridge import ShellBridge
    from vienetts_app.ui.controller import (
        QWEN_MODEL_ROLES,
        STUDIO_CLIP_ROLES,
        STUDIO_OP_ROLES,
    )
    from vienetts_app.ui.list_models import DictListModel
    from vienetts_app.ui.stream_playback import StreamPlaybackController
    from vienetts_app.ui.subtitle_controller import CUE_ROLES

    tmp_root = Path(sys.argv[1])
    scenarios = sys.argv[2].split(",")
    DEFAULT_VOICE = "adam_north"

    # This suite asserts Vietnamese UI copy; the app's "system" language
    # default follows the HOST locale (en_* hosts would render English and
    # break those assertions). Stub the controller's locale probe so every
    # REAL-controller scenario resolves the Vietnamese source language
    # deterministically (the fakes pin appliedLanguage = "vi" themselves).
    import vienetts_app  # repo-root anchor for committed fixtures
    import vienetts_app.ui.controller as _controller_module

    class _ViLocale:
        @staticmethod
        def system():
            return _ViLocale()

        def name(self):
            return "vi_VN"

    _controller_module.QLocale = _ViLocale


    class FakeController(QObject):
        \"\"\"AppController's QML surface, with recording slots.\"\"\"

        voicesChanged = Signal()
        busyChanged = Signal()
        progressChanged = Signal()
        errorTextChanged = Signal()
        hasAudioChanged = Signal()
        hasArtifactChanged = Signal()
        artifactPathChanged = Signal()
        playbackStateChanged = Signal()
        lastExportPathChanged = Signal()
        defaultVoiceChanged = Signal()
        outputDirChanged = Signal()
        temperatureChanged = Signal()
        speedChanged = Signal()
        silencePChanged = Signal()
        consentGivenChanged = Signal()
        previewPathChanged = Signal()
        cancelled = Signal()
        backendChanged = Signal()
        precisionChanged = Signal()
        modelRepoChanged = Signal()
        themeChanged = Signal()
        languageChanged = Signal()
        streamActiveChanged = Signal()
        streamLevelChanged = Signal()
        replayActiveChanged = Signal()
        waveformEnvelopeChanged = Signal()
        replayPositionChanged = Signal()
        replayDurationMsChanged = Signal()
        audioAvailableChanged = Signal()
        modelsMissingChanged = Signal()
        auditionVoiceIdChanged = Signal()
        auditionStateChanged = Signal()
        updateAvailableChanged = Signal()
        updateCheckingChanged = Signal()
        updateInfoChanged = Signal()
        cudaRuntimeStateChanged = Signal()
        cudaRuntimeProgressChanged = Signal()
        cudaRuntimeStorageChanged = Signal()
        cudaRuntimeErrorChanged = Signal()
        cudaRuntimeSupportedChanged = Signal()
        cudaRuntimeDriverChanged = Signal()
        localCudaRuntimesChanged = Signal()
        studioProjectChanged = Signal()
        studioEnvelopeChanged = Signal()
        studioControlsChanged = Signal()
        studioPendingChanged = Signal()
        studioAuditionChanged = Signal()
        studioRegenProfileChanged = Signal()
        engineProfileChanged = Signal()
        engineProfilesChanged = Signal()
        profileCatalogChanged = Signal()
        synthesisLanguageChanged = Signal()
        profileModelChanged = Signal()
        profileRuntimeChanged = Signal()
        profileReadyChanged = Signal()
        profileDeviceChanged = Signal()
        qwenRuntimeStateChanged = Signal()
        qwenRuntimeProgressChanged = Signal()
        qwenRuntimeStorageChanged = Signal()
        qwenRuntimeErrorChanged = Signal()
        qwenRuntimeSupportChanged = Signal()
        qwenVerifyChanged = Signal()
        qwenVerifyFinished = Signal(bool, str)
        preparingEngineChanged = Signal()
        qwenModelsChanged = Signal()
        qwenDeviceChanged = Signal()
        qwenVariantChanged = Signal()
        # TransportDock surface (Task 2.2): live-playback setting, export
        # format setting and the off-thread export flag.
        livePreviewChanged = Signal()
        exportFormatChanged = Signal()
        m4bBitrateChanged = Signal()
        exportingChanged = Signal()
        # Create inspector (Task 3.4): the active profile's recent voices.
        recentVoicesChanged = Signal()
        aiSettingsChanged = Signal()
        # AI dubbing runtime surface (Task 3.3 → Settings rows, Task 8.1).
        audioModelsChanged = Signal()
        ffmpegRuntimeChanged = Signal()

        def __init__(self):
            super().__init__()
            self._voices = [
                {
                    "label": "Bắc",
                    "voices": [
                        {"id": DEFAULT_VOICE, "label": "Adam — Nam · Bắc · Ấm áp"},
                        {"id": "eva_north", "label": "Eva — Nữ · Bắc · Dịu dàng"},
                    ],
                },
                {
                    "label": "Đã sao chép",
                    "voices": [{"id": "my_clone", "label": "my_clone"}],
                },
            ]
            self._busy = False
            self._progress = 0.0
            self._error_text = ""
            self._has_audio = False
            self._has_artifact = False
            self._artifact_path = ""
            self._playback_state = "idle"
            self._last_export_path = ""
            self._default_voice = DEFAULT_VOICE
            self._output_dir = str(tmp)
            self._temperature = 0.8
            self._speed = 1.0
            self._silence_p = 0.15
            self.speed_writes = []
            self.silence_p_writes = []
            self._backend = "auto"
            self._precision = "int8"
            self._theme = "system"
            self._language = "system"
            # Pinned startup language: the real controller resolves once at
            # construction; the fake fixes "vi" so assertions stay
            # host-locale independent ("en" is the only other language).
            self._applied_language = "vi"
            # Mirrors the real controller: an engine-affecting write while an
            # engine exists retires it on the spot (the flag flips False) —
            # the change applies live, so no restart banner exists at all.
            self.engine_initialized = False
            self.generate_calls = []
            self.cancel_calls = 0
            self.export_calls = []
            self.import_calls = []
            self.metrics_calls = []
            self.import_result = "Xin chào\\nThế giới"
            self._consent = False
            self._preview_path = ""
            self.consent_calls = 0
            self.add_voice_calls = []
            self.remove_voice_calls = []
            self.denoise_calls = []
            # Streaming surface (mirrors AppController FR-4.2) + which submit
            # slot the QML used ("generate" | "generateStream").
            self._stream_active = False
            self._stream_level = 0.0
            self.slot_hits = []
            self._live_preview = False
            self._export_format = "wav"
            self._m4b_bitrate = "96k"
            self._exporting = False
            # exportAudio("" | path) calls — the TransportDock's export seam
            # (main split part, Lưu nhanh, Lưu thành…); export_calls records
            # direct exportWav calls only.
            self.export_audio_calls = []
            self._model_repo = ""
            self._asr_api_base_url = ""
            self._asr_api_key = ""
            self._asr_api_model = ""
            self._llm_base_url = "http://localhost:11434/v1"
            self._llm_api_key = ""
            self._llm_model = "qwen2.5:7b"
            self._llm_model_refine = ""
            self._llm_model_translate = ""
            self._llm_model_fit = ""
            self._llm_concurrency = 0
            self._llm_timeout_s = 120
            self._llm_batch_size = 25
            # ASR/diarization picks (FR-7.1): the real asrBackends offers
            # faster_whisper only when importable — the frozen-build shape.
            self._asr_backends = ["auto", "whisper_cpp", "openai_api"]
            self._asr_backend = "auto"
            self._asr_backend_note = ""
            self._asr_cloud_fallback = False
            self._asr_model = "large-v3-turbo"
            self._diarization_device = "auto"
            self._audiocpp_variants = ["cpu", "cuda12.4", "cuda13.3", "vulkan"]
            # Optional audio models (AppController.audioModels row shape).
            self._audio_models = [
                {
                    "id": model_id, "label": model_id, "filename": model_id + ".bin",
                    "sizeBytes": size, "license": lic, "source": "https://example.com",
                    "installed": installed, "path": "", "busy": False,
                }
                for model_id, size, lic, installed in (
                    ("whisper-vad-silero-v6.2.0", 885_098, "MIT", False),
                    ("silero-vad", 2_327_524, "MIT", True),
                    ("speaker-embedding", 29_596_978, "Apache-2.0", False),
                )
            ]
            self._audio_model_busy_id = ""
            self._audio_model_status = ""
            self.audio_model_calls = []
            # Managed ffmpeg (ffmpegRuntimeStatus map): a system ffmpeg on an
            # unpublished cell, so dubbing works and install shows guidance.
            self._ffmpeg_status = {
                "cell": "macos-arm64", "downloadable": False, "managed": False,
                "available": True, "ffmpeg": "/opt/homebrew/bin/ffmpeg",
                "ffprobe": "/opt/homebrew/bin/ffprobe", "version": "7.1",
                "note": "Cài bằng Homebrew: brew install ffmpeg",
                "license": "GPL-3.0-or-later", "source": "https://ffmpeg.org/",
                "sizeBytes": 0,
            }
            self._ffmpeg_busy = False
            self._ffmpeg_message = ""
            self.ffmpeg_calls = []
            # FR-7.2 readiness: what transcription lacks ("" = ASR can run)
            # and the macOS whisper.cpp install guidance.
            self._asr_setup_hint = ""
            self._whisper_cpp_runtime_note = ""
            self.asr_refresh_calls = 0
            # Replay surface (Phát/Dừng toggle): QML drives replay/stopReplay
            # and binds text/icon to replayActive.
            self._replay_active = False
            self.replay_calls = 0
            self.stop_replay_calls = 0
            # PlaybackWaveform feed: empty overview + parked playhead until a
            # host scenario flips them (mirrors post-done real state).
            self._waveform_envelope: list[float] = []
            self._replay_position = 0.0
            self._replay_duration_ms = 0
            # FR-4.6a seam: audio OUTPUT availability gates tab playback
            # buttons. Default True so export-first play flows stay asserted;
            # ui_shell covers the unavailable-device side with the REAL
            # controller's injected probe.
            self._audio_available = True
            # Main.qml's models-missing scrim binds controller.modelsMissing;
            # leaving it undefined makes that binding assign [undefined] to
            self._models_missing = False
            self._audition_voice_id = ""
            self._audition_state = "idle"
            self.audition_calls = []
            self._recent_voices = []
            # Update-check surface (mirrors the real controller): pinned
            # version/platform, no network offscreen — scenarios flip the
            # properties to drive the Settings card states directly.
            self._app_version = "0.1.5"
            self._update_platform_key = "linux-x64"
            self._update_available = False
            self._update_checking = False
            self._update_latest_version = ""
            self._update_release_url = ""
            self._update_asset_name = ""
            self._update_asset_url = ""
            self._update_other_assets: list[dict[str, object]] = []
            self._update_error = ""
            self.check_updates_calls = 0
            # Managed CUDA runtime surface: it remains inert at startup.
            # Settings must only inspect/download/discover after an explicit
            # user action, so all state transitions below are test-driven.
            self._cuda_runtime_supported = True
            self._cuda_runtime_state = "unavailable"
            self._cuda_runtime_progress = 0.0
            self._cuda_runtime_installed_bytes = 0
            self._cuda_runtime_required_bytes = 1_024
            self._cuda_runtime_error = ""
            self._cuda_runtime_driver_checked = True
            self._cuda_runtime_driver_ready = True
            self._local_cuda_runtimes = []
            self.cuda_install_calls = 0
            self.cuda_cancel_calls = 0
            self.cuda_remove_calls = 0
            self.cuda_discover_calls = 0
            self.cuda_refresh_calls = 0
            # Mini-studio surface (mirrors AppController Task 4): the fake
            # opens a canned two-clip project so scenarios pin QML wiring.
            self._has_studio_project = False
            self._studio_clips = []
            self._studio_envelope = []
            self.studio_open_calls = []
            self.studio_preview_calls = 0
            self.studio_gain_calls = []
            self.studio_stage_gain_calls = []
            self.studio_apply_calls = 0
            self._studio_pending_count = 0
            self.studio_regen_calls = []
            self.studio_preview_clip_calls = []
            self._studio_ops = []
            self._studio_controls = {
                "gain": 0.0, "speed": 1.0, "gap": 500, "fade": 200, "fadeIn": 0, "fadeOut": 0,
            }
            # Row-level Studio models, synced like AppController's (perf 6.4).
            self._studio_clip_model = DictListModel(STUDIO_CLIP_ROLES, key="id", parent=self)
            self._studio_op_model = DictListModel(STUDIO_OP_ROLES, key="index", parent=self)
            self.studioProjectChanged.connect(
                lambda: (
                    self._studio_clip_model.sync(self._studio_clips),
                    self._studio_op_model.sync(self._studio_ops),
                )
            )
            self._studio_duration_ms = 0
            self._studio_regen_clip_id = ""
            # Engine-mismatch offer (Task 6.3): a refused re-synthesis arms the
            # required profile, the banner names it, and the switch action is
            # what the button calls.
            self._studio_regen_profile = ""
            self._studio_regen_profile_label = ""
            self.studio_switch_calls = []
            # Clip audition + range edits (mirrors AppController's studio
            # surface): the dock switches from the mix to the clip it is
            # actually playing, and the selection toolbar reaches the two
            # millisecond-based range slots.
            self._studio_clip_playing_id = ""
            self._studio_clip_duration_ms = 0
            self._studio_clip_envelope = []
            self.studio_revert_calls = []
            self.studio_delete_calls = []
            self.studio_trim_range_calls = []
            self.studio_cut_range_calls = []
            # Engine-profile surface (Tasks 5.1/6.1): the shared profile +
            # language pickers bind these, so scenarios flip every readiness
            # branch directly (no engine, no model, no probe).
            self._engine_profile = "vieneu"
            self._engine_profile_label = "VieNeu-TTS v3 Turbo"
            self._profile_device = "cpu"
            self._profile_model_state = "ready"
            self._profile_model_error = ""
            self._profile_runtime_state = "ready"
            self._profile_runtime_error = ""
            self._synthesis_language = "vi"
            self._profile_languages = [
                {"code": "vi", "label": "Tiếng Việt", "modelName": "", "isAuto": False},
                {"code": "en", "label": "English", "modelName": "", "isAuto": False},
            ]
            # Voice catalogs of the ACTIVE profile (Task 6.2): the shared picker
            # renders these instead of the VieNeu catalog, so scenarios flip the
            # profile and its catalogs together, exactly like the real
            # controller republishes them on a switch. VieNeu's clones ARE its
            # saved SDK names (the real controller reads the same registry for
            # profileClones), so the seed mirrors the "Đã sao chép" group.
            self._profile_voices = []
            self._profile_clones = [
                {"id": "my_clone", "label": "my_clone", "transcript": ""}
            ]
            self.switch_profile_calls = []
            self.set_language_calls = []
            # Qwen settings surface (Task 6.1): device choice + managed runtime
            # + both checkpoints. Inert until a scenario drives it — the real
            # cards must not inspect, download or import on their own.
            self._qwen_runtime_supported = True
            self._qwen_runtime_state = "unavailable"
            self._qwen_runtime_progress = 0.0
            self._qwen_runtime_installed_bytes = 0
            self._qwen_runtime_required_bytes = 2_147_483_648
            self._qwen_runtime_error = ""
            self._qwen_runtime_variant = "Linux x64 · CUDA"
            self._qwen_resolved_device = "cpu"
            self._qwen_device = "auto"
            # Task 5.1 surface: the (format, quantization) selection drives the
            # device vocabulary, model rows, storage roots and the runtime
            # label. Device preferences are per-format — a GGUF pick must not
            # rewrite the official one.
            self._qwen_device_gguf = "auto"
            self._qwen_model_format = "gguf"  # the app default (models.Settings)
            self._qwen_gguf_quantization = "Q8_0"
            self.qwen_variant_calls = []
            self._qwen_shared_bytes = 686_752_126
            self._qwen_models = self._gguf_model_rows()
            self._qwen_model_list = DictListModel(QWEN_MODEL_ROLES, key="key", parent=self)
            self._sync_qwen_model_list()
            self.qwenModelsChanged.connect(self._sync_qwen_model_list)
            self.engineProfileChanged.connect(self._sync_qwen_model_list)
            self.qwenVariantChanged.connect(self._sync_qwen_model_list)
            self.qwen_install_calls = 0
            self.qwen_cancel_calls = 0
            self.qwen_repair_calls = 0
            self.qwen_remove_calls = 0
            self.qwen_verify_calls = 0
            self._qwen_verify_message = ""
            self.qwen_refresh_calls = 0
            self.qwen_open_dir_calls = []
            self.qwen_model_calls = []
            self.qwen_import_calls = []
            self.qwen_device_calls = []

        @Property("QVariantList", notify=voicesChanged)
        def voices(self):
            return self._voices

        @Property("QVariantList", notify=recentVoicesChanged)
        def recentVoices(self):
            return self._recent_voices

        @recentVoices.setter
        def recentVoices(self, rows):
            self._recent_voices = list(rows)
            self.recentVoicesChanged.emit()

        @Property(bool, notify=busyChanged)
        def busy(self):
            return self._busy

        @busy.setter
        def busy(self, value):
            self._mutate("_busy", bool(value), self.busyChanged)

        @Property(float, notify=progressChanged)
        def progress(self):
            return self._progress

        @progress.setter
        def progress(self, value):
            self._mutate("_progress", float(value), self.progressChanged)

        @Property(str, notify=errorTextChanged)
        def errorText(self):
            return self._error_text

        @errorText.setter
        def errorText(self, value):
            self._mutate("_error_text", str(value), self.errorTextChanged)

        @Property(bool, notify=hasAudioChanged)
        def hasAudio(self):
            return self._has_audio

        @hasAudio.setter
        def hasAudio(self, value):
            self._mutate("_has_audio", bool(value), self.hasAudioChanged)
            self._mutate("_has_artifact", bool(value), self.hasArtifactChanged)

        @Property(bool, notify=hasArtifactChanged)
        def hasArtifact(self):
            return self._has_artifact

        @hasArtifact.setter
        def hasArtifact(self, value):
            self._mutate("_has_artifact", bool(value), self.hasArtifactChanged)
            self._mutate("_has_audio", bool(value), self.hasAudioChanged)

        @Property(str, notify=artifactPathChanged)
        def artifactPath(self):
            return self._artifact_path

        @Property(str, notify=playbackStateChanged)
        def playbackState(self):
            return self._playback_state

        @playbackState.setter
        def playbackState(self, value):
            self._mutate("_playback_state", str(value), self.playbackStateChanged)

        @Property(str, notify=lastExportPathChanged)
        def lastExportPath(self):
            return self._last_export_path

        @lastExportPath.setter
        def lastExportPath(self, value):
            self._mutate("_last_export_path", str(value), self.lastExportPathChanged)

        @Property(str, notify=defaultVoiceChanged)
        def defaultVoice(self):
            return self._default_voice

        @defaultVoice.setter
        def defaultVoice(self, value):
            self._mutate("_default_voice", str(value), self.defaultVoiceChanged)

        @Property(str, notify=outputDirChanged)
        def outputDir(self):
            return self._output_dir

        @outputDir.setter
        def outputDir(self, value):
            self._mutate("_output_dir", str(value), self.outputDirChanged)

        @Property(str, notify=backendChanged)
        def backend(self):
            return self._backend

        @backend.setter
        def backend(self, value):
            if self._mutate("_backend", str(value), self.backendChanged):
                self.engine_initialized = False

        @Property(str, notify=precisionChanged)
        def precision(self):
            return self._precision

        @precision.setter
        def precision(self, value):
            if self._mutate("_precision", str(value), self.precisionChanged):
                self.engine_initialized = False

        @Property(str, notify=modelRepoChanged)
        def modelRepo(self):
            return self._model_repo

        @modelRepo.setter
        def modelRepo(self, value):
            if self._mutate("_model_repo", str(value).strip(), self.modelRepoChanged):
                self.engine_initialized = False

        @Property(str, notify=themeChanged)
        def theme(self):
            return self._theme

        @theme.setter
        def theme(self, value):
            self._mutate("_theme", str(value), self.themeChanged)

        @Property(str, notify=languageChanged)
        def language(self):
            return self._language

        @language.setter
        def language(self, value):
            self._mutate("_language", str(value), self.languageChanged)

        @Property(str, constant=True)
        def appliedLanguage(self):
            return self._applied_language

        @Property(float, notify=temperatureChanged)
        def temperature(self):
            return self._temperature

        @temperature.setter
        def temperature(self, value):
            self._mutate("_temperature", float(value), self.temperatureChanged)

        @Property(float, notify=speedChanged)
        def speed(self):
            return self._speed

        @speed.setter
        def speed(self, value):
            if self._mutate("_speed", float(value), self.speedChanged):
                self.speed_writes.append(float(value))

        @Property(float, notify=silencePChanged)
        def silenceP(self):
            return self._silence_p

        @silenceP.setter
        def silenceP(self, value):
            if self._mutate("_silence_p", float(value), self.silencePChanged):
                self.silence_p_writes.append(float(value))

        def _mutate(self, attr, value, signal):
            if value != getattr(self, attr):
                setattr(self, attr, value)
                signal.emit()
                return True
            return False

        @Slot(str, str)
        def generate(self, text, voice):
            self.generate_calls.append([str(text), str(voice)])
            self.slot_hits.append("generate")

        @Slot(str, str)
        def generateStream(self, text, voice):
            # Same recording shape as generate() so existing assertions on
            # generate_calls keep working; slot_hits pins WHICH seam ran.
            self.generate_calls.append([str(text), str(voice)])
            self.slot_hits.append("generateStream")

        @Property(bool, notify=streamActiveChanged)
        def streamActive(self):
            return self._stream_active

        @streamActive.setter
        def streamActive(self, value):
            self._mutate("_stream_active", bool(value), self.streamActiveChanged)

        @Property(float, notify=streamLevelChanged)
        def streamLevel(self):
            return self._stream_level

        @streamLevel.setter
        def streamLevel(self, value):
            # Real controller clamps to 0..1 — mirror that so bindings see
            # the same numeric domain offscreen.
            clamped = max(0.0, min(float(value), 1.0))
            self._mutate("_stream_level", clamped, self.streamLevelChanged)

        @Property(bool, notify=replayActiveChanged)
        def replayActive(self):
            return self._replay_active

        @replayActive.setter
        def replayActive(self, value):
            self._mutate("_replay_active", bool(value), self.replayActiveChanged)

        # PlaybackWaveform feed (mirrors the real NOTIFY-backed properties).
        @Property("QVariantList", notify=waveformEnvelopeChanged)
        def waveformEnvelope(self):
            return self._waveform_envelope

        @waveformEnvelope.setter
        def waveformEnvelope(self, value):
            self._mutate("_waveform_envelope", list(value), self.waveformEnvelopeChanged)

        @Property(float, notify=replayPositionChanged)
        def replayPosition(self):
            return self._replay_position

        @replayPosition.setter
        def replayPosition(self, value):
            clamped = max(0.0, min(float(value), 1.0))
            self._mutate("_replay_position", clamped, self.replayPositionChanged)

        @Property(int, notify=replayDurationMsChanged)
        def replayDurationMs(self):
            return self._replay_duration_ms

        @replayDurationMs.setter
        def replayDurationMs(self, value):
            self._mutate("_replay_duration_ms", max(0, int(value)), self.replayDurationMsChanged)

        @Slot()
        def replay(self):
            self.replay_calls += 1

        @Slot()
        def stopReplay(self):
            self.stop_replay_calls += 1
            # AppController drops the clip audition on stop; the dock must fall
            # back to describing the whole mix.
            self._mutate("_studio_clip_playing_id", "", self.studioAuditionChanged)
            self._mutate("_studio_clip_duration_ms", 0, self.studioAuditionChanged)
            self._mutate("_studio_clip_envelope", [], self.studioAuditionChanged)

        @Property(bool, notify=audioAvailableChanged)
        def audioAvailable(self):
            return self._audio_available

        @audioAvailable.setter
        def audioAvailable(self, value):
            self._mutate("_audio_available", bool(value), self.audioAvailableChanged)

        @Property(bool, notify=modelsMissingChanged)
        def modelsMissing(self):
            # Getter-only: the fake never raises the models-missing
            # condition (ui_shell owns that surface).
            return self._models_missing

        @Slot()
        def cancel(self):
            self.cancel_calls += 1

        def attach_file_playback(self, playback):
            # create_app wires the temp-file replay player onto any
            # controller (RAM replay, other session's feature) — record it
            # like the real AppController's seam would.
            self.file_playback = playback

        @Slot(str, result=bool)
        def exportWav(self, path):
            # "" means export to the default dir; write a real tiny WAV so
            # the wav_exists assertion on the export flows is genuine.
            self.export_calls.append(str(path))
            target = Path(path) if str(path).strip() else tmp / "quick_export.wav"
            write_wav_file(np.linspace(-0.2, 0.2, 480).astype(np.float32), target)
            self._mutate("_last_export_path", str(target), self.lastExportPathChanged)
            return True

        @Slot(str, result=bool)
        def exportAudio(self, path):
            # The dock's export seam: "" = output dir in the exportFormat
            # setting, else the suffix picks the format. Writes a real tiny
            # file (WAV payload) so the export flows' file checks are genuine.
            self.export_audio_calls.append([str(path), self._export_format])
            target = (Path(path) if str(path).strip()
                      else tmp / f"quick_export.{self._export_format}")
            # WAV bytes whatever the suffix: soundfile would infer MP3 from
            # ".mp3" and reject the FLOAT subtype inside this Qt slot.
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(
                encode_wav_bytes(np.linspace(-0.2, 0.2, 480).astype(np.float32))
            )
            self._mutate("_last_export_path", str(target), self.lastExportPathChanged)
            return True

        @Property(bool, notify=livePreviewChanged)
        def livePreview(self):
            return self._live_preview

        @livePreview.setter
        def livePreview(self, value):
            self._mutate("_live_preview", bool(value), self.livePreviewChanged)

        @Property(str, notify=exportFormatChanged)
        def exportFormat(self):
            return self._export_format

        @exportFormat.setter
        def exportFormat(self, value):
            if str(value) in ("wav", "mp3"):
                self._mutate("_export_format", str(value), self.exportFormatChanged)

        @Property(str, notify=m4bBitrateChanged)
        def m4bBitrate(self):
            return self._m4b_bitrate

        @m4bBitrate.setter
        def m4bBitrate(self, value):
            if str(value) in ("64k", "96k", "128k"):
                self._mutate("_m4b_bitrate", str(value), self.m4bBitrateChanged)

        @Slot(str)
        def setM4bBitrate(self, value):
            self.m4bBitrate = value

        @Property(bool, notify=exportingChanged)
        def exporting(self):
            return self._exporting

        @Slot(str, result=bool)
        def importDocument(self, path):
            # The create page's import seam, async contract (bead 12k): path in,
            # True back when accepted; the text lands synchronously on
            # documentImported — same shape the real pool path delivers.
            self.import_calls.append(str(path))
            if self.import_result:
                self.documentImported.emit(str(path), self.import_result)
            return True

        @Slot(str, result=int)
        def wordCount(self, text):
            # Metric-chip seam (bead m9mr): delegate to the REAL core
            # functions so the smoke assertions pin QML wiring + math.
            return count_words(str(text))

        @Slot(str, result=int)
        def estimateDurationSeconds(self, text):
            return estimate_duration_seconds(str(text))

        @Slot(str, result="QVariantMap")
        def textMetrics(self, text):
            # The debounced chip seam: counts calls so the driver can prove
            # a typing burst costs ONE metric pass, not one per keystroke.
            self.metrics_calls.append(str(text))
            return {
                "words": count_words(str(text)),
                "seconds": estimate_duration_seconds(str(text)),
            }

        documentImported = Signal(str, str)
        importingChanged = Signal()

        @Property(bool, notify=importingChanged)
        def importing(self):
            return False

        @Property(bool, notify=consentGivenChanged)
        def consentGiven(self):
            return self._consent

        @Property(str, notify=previewPathChanged)
        def previewPath(self):
            return self._preview_path

        @previewPath.setter
        def previewPath(self, value):
            self._mutate("_preview_path", str(value), self.previewPathChanged)

        @Slot()
        def acknowledgeConsent(self):
            # Flip + NOTIFY like the real controller (which also persists to
            # cloning_consent.json; the fake only needs the QML-visible bit).
            self.consent_calls += 1
            self._consent = True
            self.consentGivenChanged.emit()

        @Slot(str, str, bool, str)
        def addVoice(self, name, clip_path, denoise, transcript=""):
            # Record the call, then mirror the real controller's ASYNC
            # completion: the voice lands in the cloned catalog group and
            # voicesChanged re-renders QML pickers/lists. The transcript is
            # the capability-required reference text ("" on VieNeu).
            self.add_voice_calls.append(
                [str(name), str(clip_path), bool(denoise), str(transcript)]
            )
            self._append_cloned(str(name))
            self._profile_clones.append(
                {"id": str(name), "label": str(name), "transcript": str(transcript)}
            )
            self.voicesChanged.emit()
            self.profileCatalogChanged.emit()

        @Slot(str)
        def removeVoice(self, name):
            self.remove_voice_calls.append(str(name))
            for group in self._voices:
                if group["label"] == "Đã sao chép":
                    group["voices"] = [v for v in group["voices"] if v["id"] != str(name)]
            self._profile_clones = [
                clone for clone in self._profile_clones if clone["id"] != str(name)
            ]
            self.voicesChanged.emit()
            self.profileCatalogChanged.emit()

        @Slot(str)
        def denoisePreview(self, clip_path):
            # The real controller completes asynchronously into previewPath;
            # clone_denoise drives that completion via the property setter.
            self.denoise_calls.append(str(clip_path))

        @Property(str, notify=auditionVoiceIdChanged)
        def auditionVoiceId(self):
            return self._audition_voice_id

        @Property(str, notify=auditionStateChanged)
        def auditionState(self):
            return self._audition_state

        @Slot(str)
        def auditionVoice(self, voice):
            self.audition_calls.append(str(voice))
            self._audition_voice_id = str(voice)
            self._audition_state = "playing"
            self.auditionVoiceIdChanged.emit()
            self.auditionStateChanged.emit()

        @Slot()
        def stopAudition(self):
            self._audition_voice_id = ""
            self._audition_state = "idle"
            self.auditionVoiceIdChanged.emit()
            self.auditionStateChanged.emit()

        @Property(bool, notify=studioProjectChanged)
        def hasStudioProject(self):
            return self._has_studio_project

        @Property("QVariantList", notify=studioProjectChanged)
        def studioClips(self):
            return self._studio_clips

        @Property("QVariantList", notify=studioEnvelopeChanged)
        def studioEnvelope(self):
            return self._studio_envelope

        @Slot(str, str, result=bool)
        def openInStudio(self, owner, text):
            self.studio_open_calls.append([str(owner), str(text)])
            self._mutate("_has_studio_project", True, self.studioProjectChanged)
            self._mutate(
                "_studio_clips",
                [
                    {
                        "id": "c0",
                        "label": "1",
                        "text": "hello",
                        "duration": 1.0,
                        "duration_str": "1.0s",
                        # Provenance (Task 6.3): the engine that produced the
                        # clip's audio, and the language it ran with.
                        "profile": "vieneu",
                        "profileLabel": "VieNeu-TTS v3 Turbo",
                        "language": "vi",
                    },
                    {
                        "id": "c1",
                        "label": "2",
                        "text": "world",
                        "duration": 1.0,
                        "duration_str": "1.0s",
                        # A clip whose audio predates engine provenance: the UI
                        # names VieNeu rather than claiming an unknown engine.
                        "profile": "",
                        "profileLabel": "",
                        "language": "",
                    },
                ],
                self.studioProjectChanged,
            )
            self._mutate("_studio_envelope", [0.5] * 160, self.studioEnvelopeChanged)
            self._mutate("_studio_duration_ms", 2000, self.studioProjectChanged)
            return True

        @Slot(result=bool)
        def studioPreview(self):
            self.studio_preview_calls += 1
            return True

        @Slot(float, result=bool)
        def studioPushGain(self, db):
            self.studio_gain_calls.append(float(db))
            return True

        # Pending-edit seam (Task 4.3/4.4): the Hiệu ứng panel stages, and
        # "Áp dụng N thay đổi" commits. studioPendingControls is deliberately
        # absent: the panel then falls back to studioControls.
        @Property(int, notify=studioPendingChanged)
        def studioPendingCount(self):
            return self._studio_pending_count

        @Slot(float, result=bool)
        def studioStageGain(self, db):
            self.studio_stage_gain_calls.append(float(db))
            self._mutate("_studio_pending_count", 1, self.studioPendingChanged)
            return True

        @Slot(result=bool)
        def studioApplyPending(self):
            self.studio_apply_calls += 1
            self._mutate("_studio_pending_count", 0, self.studioPendingChanged)
            return True

        @Property("QVariantList", notify=studioProjectChanged)
        def studioOps(self):
            return self._studio_ops

        @Property(QObject, constant=True)
        def studioClipModel(self):
            return self._studio_clip_model

        @Property(QObject, constant=True)
        def studioOpModel(self):
            return self._studio_op_model

        @Property(int, notify=studioProjectChanged)
        def studioClipCount(self):
            return len(self._studio_clips)

        @Property(int, notify=studioProjectChanged)
        def studioOpCount(self):
            return len(self._studio_ops)

        @Property(str, notify=studioProjectChanged)
        def studioLastOpName(self):
            return self._studio_ops[-1].get("name", "") if self._studio_ops else ""

        # The fake has no recorded steps: Undo is possible while there are
        # ops, and it drops the newest one.
        @Property(bool, notify=studioProjectChanged)
        def studioCanUndo(self):
            return bool(self._studio_ops)

        @Property(str, notify=studioProjectChanged)
        def studioUndoName(self):
            return self._studio_ops[-1].get("name", "") if self._studio_ops else ""

        @Property("QVariantMap", notify=studioControlsChanged)
        def studioControls(self):
            return self._studio_controls

        @Property(int, notify=studioProjectChanged)
        def studioDurationMs(self):
            return self._studio_duration_ms

        @Property(str, notify=studioProjectChanged)
        def studioRegenClipId(self):
            return self._studio_regen_clip_id

        @Property(str, notify=studioRegenProfileChanged)
        def studioRegenProfile(self):
            return self._studio_regen_profile

        @Property(str, notify=studioRegenProfileChanged)
        def studioRegenProfileLabel(self):
            return self._studio_regen_profile_label

        @Slot(result=bool)
        def studioSwitchToRegenProfile(self):
            # The real controller switches the engine profile and consumes the
            # offer; the fake records the call and clears the banner.
            self.studio_switch_calls.append(True)
            self._studio_regen_profile = ""
            self._studio_regen_profile_label = ""
            self.studioRegenProfileChanged.emit()
            return True

        @Slot(str, result=bool)
        def studioPreviewClip(self, clip_id):
            self.studio_preview_clip_calls.append(str(clip_id))
            # Mirror AppController: the audition publishes the clip's own
            # envelope and length so the dock stops describing the mix.
            self._mutate("_studio_clip_playing_id", str(clip_id), self.studioAuditionChanged)
            self._mutate("_studio_clip_duration_ms", 1000, self.studioAuditionChanged)
            self._mutate("_studio_clip_envelope", [0.25] * 160, self.studioAuditionChanged)
            return True

        @Property(str, notify=studioAuditionChanged)
        def studioClipPlayingId(self):
            return self._studio_clip_playing_id

        @Property(int, notify=studioAuditionChanged)
        def studioClipDurationMs(self):
            return self._studio_clip_duration_ms

        @Property("QVariantList", notify=studioAuditionChanged)
        def studioClipEnvelope(self):
            return self._studio_clip_envelope

        @Slot(int, result=bool)
        def studioRevertTo(self, index):
            self.studio_revert_calls.append(int(index))
            return True

        @Slot(str, result=bool)
        def studioDeleteClip(self, clip_id):
            self.studio_delete_calls.append(str(clip_id))
            return True

        @Slot(int, int, result=bool)
        def studioPushTrimRange(self, start_ms, end_ms):
            self.studio_trim_range_calls.append([int(start_ms), int(end_ms)])
            return True

        @Slot(int, int, result=bool)
        def studioPushCutRange(self, start_ms, end_ms):
            self.studio_cut_range_calls.append([int(start_ms), int(end_ms)])
            return True

        @Slot(str, str, result=bool)
        @Slot(str, str, str, result=bool)
        def studioRegenClip(self, clip_id, voice, new_text=""):
            self.studio_regen_calls.append([str(clip_id), str(voice)])
            return True

        # Update-check surface (mirrors the real controller 1:1).
        @Property(str, constant=True)
        def appVersion(self):
            return self._app_version


        @Property(str, constant=True)
        def supportUrl(self):
            return "https://ko-fi.com/ares9x"
        @Property(str, constant=True)
        def updatePlatformLabel(self):
            return {"windows-x64": "Windows"}.get(self._update_platform_key, "Linux")

        @Property(bool, notify=updateAvailableChanged)
        def updateAvailable(self):
            return self._update_available

        @Property(bool, notify=updateCheckingChanged)
        def updateChecking(self):
            return self._update_checking

        @Property(str, notify=updateInfoChanged)
        def updateLatestVersion(self):
            return self._update_latest_version

        @Property(str, notify=updateInfoChanged)
        def updateReleaseUrl(self):
            return self._update_release_url

        @Property(str, notify=updateInfoChanged)
        def updateAssetName(self):
            return self._update_asset_name

        @Property(str, notify=updateInfoChanged)
        def updateAssetUrl(self):
            return self._update_asset_url

        @Property("QVariantList", notify=updateInfoChanged)
        def updateOtherAssets(self):
            return list(self._update_other_assets)

        @Property(str, notify=updateInfoChanged)
        def updateError(self):
            return self._update_error

        @Slot()
        def checkForUpdates(self):
            self.check_updates_calls += 1

        @Property(str, notify=cudaRuntimeStateChanged)
        def cudaRuntimeState(self):
            return self._cuda_runtime_state

        @Property(float, notify=cudaRuntimeProgressChanged)
        def cudaRuntimeProgress(self):
            return self._cuda_runtime_progress

        @Property(int, notify=cudaRuntimeStorageChanged)
        def cudaRuntimeInstalledBytes(self):
            return self._cuda_runtime_installed_bytes

        @Property(int, notify=cudaRuntimeStorageChanged)
        def cudaRuntimeRequiredBytes(self):
            return self._cuda_runtime_required_bytes

        @Property(str, notify=cudaRuntimeErrorChanged)
        def cudaRuntimeError(self):
            return self._cuda_runtime_error

        @Property(bool, notify=cudaRuntimeSupportedChanged)
        def cudaRuntimeSupported(self):
            return self._cuda_runtime_supported

        @Property(bool, notify=cudaRuntimeDriverChanged)
        def cudaRuntimeDriverChecked(self):
            return self._cuda_runtime_driver_checked

        @Property(bool, notify=cudaRuntimeDriverChanged)
        def cudaRuntimeDriverReady(self):
            return self._cuda_runtime_driver_ready

        @Property(bool, notify=cudaRuntimeDriverChanged)
        def cudaRuntimeInstallAllowed(self):
            return self._cuda_runtime_supported and self._cuda_runtime_driver_ready

        @Property(bool, notify=cudaRuntimeStateChanged)
        def cudaRuntimeReady(self):
            return self._cuda_runtime_state == "ready"

        @Property("QVariantList", notify=localCudaRuntimesChanged)
        def localCudaRuntimes(self):
            return self._local_cuda_runtimes

        @Slot()
        def installCudaRuntime(self):
            self.cuda_install_calls += 1

        @Slot()
        def cancelCudaRuntimeInstall(self):
            self.cuda_cancel_calls += 1

        @Slot()
        def removeCudaRuntime(self):
            self.cuda_remove_calls += 1

        @Slot()
        def discoverLocalCudaRuntimes(self):
            self.cuda_discover_calls += 1

        @Slot()
        def refreshCudaRuntimeState(self):
            self.cuda_refresh_calls += 1

        # ── Engine-profile surface (Tasks 5.1/6.1) ───────────────────────
        @Property(str, notify=engineProfileChanged)
        def engineProfile(self):
            return self._engine_profile

        @Property(str, notify=engineProfileChanged)
        def engineProfileLabel(self):
            return self._engine_profile_label

        @Property(bool, notify=engineProfileChanged)
        def engineProfileIsQwen(self):
            # IA (Task 8.x): Settings binds card visibility to this single
            # boolean instead of pattern-matching the profile string in QML.
            return self._engine_profile.startswith("qwen")

        @Property("QVariantList", notify=engineProfilesChanged)
        def engineProfiles(self):
            return [
                {
                    "id": "vieneu",
                    "label": "VieNeu-TTS v3 Turbo",
                    "isDefault": True,
                    "isActive": self._engine_profile == "vieneu",
                    "supportsCloning": True,
                    "supportsPresetVoices": True,
                    "supportsInstruction": False,
                    "supportsEmotionTags": True,
                    "voicesSource": "vieneu_catalog",
                    "cloneRequirements": ["reference_clip", "consent"],
                    "runtime": "vieneu_worker",
                    "devices": ["cpu", "cuda"],
                    "generationControls": ["temperature", "speed", "silence_p"],
                    "modelRepo": "pnnbao-ump/VieNeu-TTS-v3-Turbo",
                    "modelRevision": "",
                    "sourceSampleRate": 24000,
                    "outputSampleRate": 48000,
                    "streamingGranularity": "chunk",
                    "languageCount": 2,
                    "voiceCount": 0,
                },
                {
                    "id": "qwen_custom_0_6b",
                    "label": "Qwen3-TTS CustomVoice 0.6B",
                    "isDefault": False,
                    "isActive": self._engine_profile == "qwen_custom_0_6b",
                    "supportsCloning": False,
                    "supportsPresetVoices": True,
                    "supportsInstruction": False,
                    "supportsEmotionTags": False,
                    "voicesSource": "pinned",
                    "cloneRequirements": [],
                    "runtime": "qwen_host",
                    "devices": ["cpu", "cuda", "mps"],
                    "generationControls": ["speed", "silence_p"],
                    "modelRepo": "Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice",
                    "modelRevision": "",
                    "sourceSampleRate": 24000,
                    "outputSampleRate": 24000,
                    "streamingGranularity": "chunk",
                    "languageCount": 11,
                    "voiceCount": 9,
                },
                {
                    "id": "qwen_base_0_6b",
                    "label": "Qwen3-TTS Base 0.6B",
                    "isDefault": False,
                    "isActive": self._engine_profile == "qwen_base_0_6b",
                    "supportsCloning": True,
                    "supportsPresetVoices": False,
                    "supportsInstruction": False,
                    "supportsEmotionTags": False,
                    "voicesSource": "enrollment_only",
                    "cloneRequirements": ["reference_clip", "transcript", "consent"],
                    "runtime": "qwen_host",
                    "devices": ["cpu", "cuda", "mps"],
                    "generationControls": ["speed", "silence_p"],
                    "modelRepo": "Qwen/Qwen3-TTS-12Hz-0.6B-Base",
                    "modelRevision": "",
                    "sourceSampleRate": 24000,
                    "outputSampleRate": 24000,
                    "streamingGranularity": "chunk",
                    "languageCount": 11,
                    "voiceCount": 0,
                },
            ]

        @Property("QVariantList", notify=profileCatalogChanged)
        def profileLanguages(self):
            return list(self._profile_languages)

        @Property("QVariantList", notify=profileCatalogChanged)
        def profileVoices(self):
            return list(self._profile_voices)

        @Property("QVariantList", notify=profileCatalogChanged)
        def profileClones(self):
            return list(self._profile_clones)

        @Property(str, notify=synthesisLanguageChanged)
        def synthesisLanguage(self):
            return self._synthesis_language

        @Slot(str, result=bool)
        def setSynthesisLanguage(self, language):
            self.set_language_calls.append(str(language))
            return True

        @Property(str, notify=profileDeviceChanged)
        def engineDevice(self):
            return self._profile_device

        @Property(str, notify=profileModelChanged)
        def profileModelState(self):
            return self._profile_model_state

        @Property(str, notify=profileModelChanged)
        def profileModelError(self):
            return self._profile_model_error

        @Property(bool, notify=profileModelChanged)
        def profileModelReady(self):
            return self._profile_model_state == "ready"

        @Property(str, notify=profileRuntimeChanged)
        def profileRuntimeState(self):
            return self._profile_runtime_state

        @Property(str, notify=profileRuntimeChanged)
        def profileRuntimeError(self):
            return self._profile_runtime_error

        @Property(bool, notify=profileReadyChanged)
        def profileReady(self):
            return self._profile_model_state == "ready" and self._profile_runtime_state == "ready"

        @Slot(str, result=bool)
        def switchEngineProfile(self, profile):
            self.switch_profile_calls.append(str(profile))
            self._engine_profile = str(profile)
            self._engine_profile_label = {
                "vieneu": "VieNeu-TTS v3 Turbo",
                "qwen_custom_0_6b": "Qwen3-TTS CustomVoice 0.6B",
                "qwen_base_0_6b": "Qwen3-TTS Base 0.6B",
            }.get(self._engine_profile, self._engine_profile_label)
            self.engineProfileChanged.emit()
            self.engineProfilesChanged.emit()
            return True

        # ── Qwen settings surface (Task 6.1) ─────────────────────────────
        @Property(bool, notify=qwenRuntimeSupportChanged)
        def qwenRuntimeSupported(self):
            return self._qwen_runtime_supported

        @Property(str, notify=qwenRuntimeSupportChanged)
        def qwenRuntimeVariantLabel(self):
            return self._qwen_runtime_variant

        @Property(str, notify=qwenRuntimeStateChanged)
        def qwenRuntimeState(self):
            return self._qwen_runtime_state

        @Property(float, notify=qwenRuntimeProgressChanged)
        def qwenRuntimeProgress(self):
            return self._qwen_runtime_progress

        @Property("qlonglong", notify=qwenRuntimeStorageChanged)
        def qwenRuntimeInstalledBytes(self):
            return self._qwen_runtime_installed_bytes

        @Property("qlonglong", notify=qwenRuntimeStorageChanged)
        def qwenRuntimeRequiredBytes(self):
            return self._qwen_runtime_required_bytes

        @Property(str, notify=qwenRuntimeErrorChanged)
        def qwenRuntimeError(self):
            return self._qwen_runtime_error

        @Property(bool, notify=qwenRuntimeStateChanged)
        def qwenRuntimeReady(self):
            return self._qwen_runtime_state == "ready"

        @Property(bool, notify=qwenRuntimeStateChanged)
        def qwenRuntimeBusy(self):
            return self._qwen_runtime_state in ("downloading", "validating")

        @Property(bool, notify=qwenVerifyChanged)
        def qwenVerifying(self):
            return False

        @Property(str, notify=qwenVerifyChanged)
        def qwenVerifyMessage(self):
            return self._qwen_verify_message

        @Property(bool, notify=preparingEngineChanged)
        def preparingEngine(self):
            return False

        @Slot(result=bool)
        def verifyQwenFiles(self):
            # Settles inline with a finding, so the card's failure colour
            # path is exercised.
            self.qwen_verify_calls += 1
            self._qwen_verify_message = "Phát hiện tệp thiếu hoặc hỏng — model.gguf"
            self.qwenVerifyChanged.emit()
            self.qwenVerifyFinished.emit(False, self._qwen_verify_message)
            return True

        def _model_row(self, key, profile, label, required):
            return {
                "key": key,
                "profile": profile,
                "label": label,
                "format": "gguf" if "-" in key else "official",
                "quantization": key.rpartition("-")[2] if "-" in key else "",
                "engine": "qwentts_cpp" if "-" in key else "pytorch",
                "state": "unavailable",
                "ready": False,
                "installedBytes": 0,
                "requiredBytes": required,
                "progress": 0.0,
                "error": "",
                "busy": False,
                "isActive": False,
                "isSelected": True,
            }

        def _official_model_rows(self):
            return [
                self._model_row(
                    "customvoice", "qwen_custom_0_6b",
                    "Qwen3-TTS CustomVoice 0.6B", 2_498_386_873,
                ),
                self._model_row(
                    "base", "qwen_base_0_6b",
                    "Qwen3-TTS Base 0.6B", 2_516_104_532,
                ),
            ]

        def _gguf_model_rows(self):
            rows = []
            for profile_key, profile, label in (
                ("customvoice", "qwen_custom_0_6b", "Qwen3-TTS CustomVoice 0.6B"),
                ("base", "qwen_base_0_6b", "Qwen3-TTS Base 0.6B"),
            ):
                for quant in ("Q8_0", "Q4_K_M"):
                    row = self._model_row(
                        f"{profile_key}-{quant}", profile,
                        f"{label} · {quant}", 524_288_000,
                    )
                    row["isSelected"] = quant == self._qwen_gguf_quantization
                    rows.append(row)
            return rows

        def _sync_qwen_model_list(self):
            self._qwen_model_list.sync(self.qwenModels)

        @Property(QObject, constant=True)
        def qwenModelsModel(self):
            return self._qwen_model_list

        @Property("QVariantList", notify=qwenModelsChanged)
        def qwenModels(self):
            return [dict(row) for row in self._qwen_models]

        @Property("qlonglong", notify=qwenModelsChanged)
        def qwenSharedBytes(self):
            # The GGUF codec is per-quantization, smaller than the shared
            # official tokenizer tree.
            return 157_286_400 if self._qwen_model_format == "gguf" else self._qwen_shared_bytes

        @Property(bool, notify=qwenModelsChanged)
        def qwenModelBusy(self):
            return any(row["busy"] for row in self._qwen_models)

        @Property(str, notify=qwenModelsChanged)
        def qwenModelStoragePath(self):
            leaf = "gguf-models" if self._qwen_model_format == "gguf" else "models"
            return str(tmp / "qwen" / leaf)

        @Property(str, notify=qwenDeviceChanged)
        def qwenDevice(self):
            return (
                self._qwen_device_gguf
                if self._qwen_model_format == "gguf"
                else self._qwen_device
            )

        @Property("QVariantList", notify=qwenDeviceChanged)
        def qwenDeviceOptions(self):
            pref = self.qwenDevice
            options = [
                {
                    "value": "auto",
                    "label": "Tự động (khuyến nghị)",
                    "supported": True,
                    "reason": "",
                    "active": pref == "auto",
                    "resolved": self._qwen_resolved_device,
                },
                {
                    "value": "cpu",
                    "label": "CPU",
                    "supported": True,
                    "reason": "",
                    "active": pref == "cpu",
                    "resolved": "cpu",
                },
                {
                    "value": "cuda",
                    "label": "CUDA (NVIDIA)",
                    "supported": False,
                    "reason": "Không phát hiện GPU NVIDIA trên máy này.",
                    "active": pref == "cuda",
                    "resolved": "cuda",
                },
            ]
            # The native backend speaks Metal; the PyTorch one speaks MPS —
            # the picker must offer exactly one vocabulary.
            options.append(
                {
                    "value": "metal",
                    "label": "Metal (Apple Silicon)",
                    "supported": False,
                    "reason": "Nền tảng này không có runtime Qwen cho thiết bị đã chọn.",
                    "active": pref == "metal",
                    "resolved": "metal",
                }
                if self._qwen_model_format == "gguf"
                else {
                    "value": "mps",
                    "label": "MPS (Apple Silicon)",
                    "supported": False,
                    "reason": "Nền tảng này không có runtime Qwen cho thiết bị đã chọn.",
                    "active": pref == "mps",
                    "resolved": "mps",
                }
            )
            return options

        @Property(str, notify=qwenDeviceChanged)
        def qwenCpuGuidance(self):
            if not self._qwen_runtime_supported:
                return ""
            resolved = (
                self._qwen_resolved_device if self._qwen_device == "auto" else self._qwen_device
            )
            if resolved != "cpu":
                return ""
            return (
                "Chạy Qwen trên CPU sẽ rất chậm (chậm hơn nhiều lần so với GPU). "
                "Hãy cài runtime CPU nếu máy không có GPU, và dùng văn bản ngắn để thử trước."
            )

        @Slot(str, result=bool)
        def setQwenDevice(self, device):
            self.qwen_device_calls.append(str(device))
            # Per-format preference, mirroring the real controller's
            # qwen_device / qwen_gguf_device split.
            if self._qwen_model_format == "gguf":
                self._qwen_device_gguf = str(device)
            else:
                self._qwen_device = str(device)
            self.qwenDeviceChanged.emit()
            return True

        # ── variant selection surface (Task 5.1) ─────────────────────────
        @Property(str, notify=qwenVariantChanged)
        def qwenModelFormat(self):
            return self._qwen_model_format

        @Property(str, notify=qwenVariantChanged)
        def qwenGgufQuantization(self):
            return self._qwen_gguf_quantization

        @Property(str, notify=qwenVariantChanged)
        def qwenEngine(self):
            return "qwentts_cpp" if self._qwen_model_format == "gguf" else "pytorch"

        @Property(str, notify=qwenVariantChanged)
        def qwenEngineLabel(self):
            return "qwentts.cpp" if self._qwen_model_format == "gguf" else "PyTorch"

        @Property("QVariantList", notify=qwenVariantChanged)
        def qwenVariantOptions(self):
            options = [
                {
                    "id": "official",
                    "format": "official",
                    "quantization": "",
                    "engine": "pytorch",
                    "engineLabel": "PyTorch",
                    "label": "Trọng lượng đầy đủ (PyTorch)",
                    "active": self._qwen_model_format == "official",
                }
            ]
            for quant in ("Q8_0", "Q4_K_M"):
                options.append(
                    {
                        "id": f"gguf-{quant}",
                        "format": "gguf",
                        "quantization": quant,
                        "engine": "qwentts_cpp",
                        "engineLabel": "qwentts.cpp",
                        "label": f"GGUF {quant} · qwentts.cpp",
                        "active": self._qwen_model_format == "gguf"
                        and self._qwen_gguf_quantization == quant,
                    }
                )
            return options

        @Slot(str, str, result=bool)
        def setQwenVariant(self, model_format, quantization=""):
            fmt = str(model_format)
            # Blank = the remembered choice (Q8_0 only seeds the FIRST pick).
            quant = str(quantization) or self._qwen_gguf_quantization or "Q8_0"
            self.qwen_variant_calls.append([fmt, str(quantization)])
            if fmt == "official":
                changed = self._qwen_model_format != "official"
                self._qwen_model_format = "official"
            elif fmt == "gguf":
                changed = (
                    self._qwen_model_format != "gguf"
                    or quant != self._qwen_gguf_quantization
                )
                self._qwen_model_format = "gguf"
                self._qwen_gguf_quantization = quant
            else:
                return False
            if not changed:
                return True
            # The real controller republishes the format's own surface:
            # variant-keyed model rows, the cell label, per-format device
            # vocabulary and storage roots.
            self._qwen_models = (
                self._gguf_model_rows() if fmt == "gguf" else self._official_model_rows()
            )
            self._qwen_runtime_variant = (
                "Linux x64 · CPU" if fmt == "gguf" else "Linux x64 · CUDA"
            )
            if str(self._engine_profile).startswith("qwen"):
                self._profile_model_state = "checking"
                self._profile_runtime_state = "checking"
                self.profileModelChanged.emit()
                self.profileRuntimeChanged.emit()
                self.profileReadyChanged.emit()
            self.qwenVariantChanged.emit()
            self.qwenDeviceChanged.emit()
            self.qwenRuntimeSupportChanged.emit()
            self.qwenRuntimeStateChanged.emit()
            self.qwenRuntimeStorageChanged.emit()
            self.qwenModelsChanged.emit()
            return True

        @Slot()
        def refreshQwenState(self):
            self.qwen_refresh_calls += 1

        @Slot()
        def installQwenRuntime(self):
            self.qwen_install_calls += 1

        @Slot()
        def repairQwenRuntime(self):
            self.qwen_repair_calls += 1

        @Slot()
        def cancelQwenRuntimeInstall(self):
            self.qwen_cancel_calls += 1

        @Slot()
        def removeQwenRuntime(self):
            self.qwen_remove_calls += 1

        @Slot(str)
        def importQwenRuntimePack(self, source):
            self.qwen_import_calls.append(["runtime", "", str(source)])

        @Slot(str)
        def installQwenModel(self, profile_key):
            self.qwen_model_calls.append(["install", str(profile_key)])

        @Slot(str)
        def repairQwenModel(self, profile_key):
            self.qwen_model_calls.append(["repair", str(profile_key)])

        @Slot(str)
        def cancelQwenModelDownload(self, profile_key):
            self.qwen_model_calls.append(["cancel", str(profile_key)])

        @Slot(str)
        def removeQwenModel(self, profile_key):
            self.qwen_model_calls.append(["remove", str(profile_key)])

        @Slot(str, str)
        def importQwenModelPack(self, profile_key, source):
            self.qwen_import_calls.append(["model", str(profile_key), str(source)])

        @Slot(result=bool)
        def openQwenRuntimeDir(self):
            self.qwen_open_dir_calls.append("runtime")
            return True

        @Slot(result=bool)
        def openQwenModelDir(self):
            self.qwen_open_dir_calls.append("models")
            return True

        @Property(str, notify=aiSettingsChanged)
        def asrApiBaseUrl(self):
            return self._asr_api_base_url

        @asrApiBaseUrl.setter
        def asrApiBaseUrl(self, value):
            self._asr_api_base_url = str(value).strip()
            self.aiSettingsChanged.emit()

        @Property(str, notify=aiSettingsChanged)
        def asrApiKey(self):
            return self._asr_api_key

        @asrApiKey.setter
        def asrApiKey(self, value):
            self._asr_api_key = str(value).strip()
            self.aiSettingsChanged.emit()

        @Property(str, notify=aiSettingsChanged)
        def asrApiModel(self):
            return self._asr_api_model

        @asrApiModel.setter
        def asrApiModel(self, value):
            self._asr_api_model = str(value).strip()
            self.aiSettingsChanged.emit()

        @Property(str, notify=aiSettingsChanged)
        def llmBaseUrl(self):
            return self._llm_base_url

        @llmBaseUrl.setter
        def llmBaseUrl(self, value):
            self._llm_base_url = str(value).strip()
            self.aiSettingsChanged.emit()

        @Property(str, notify=aiSettingsChanged)
        def llmApiKey(self):
            return self._llm_api_key

        @llmApiKey.setter
        def llmApiKey(self, value):
            self._llm_api_key = str(value).strip()
            self.aiSettingsChanged.emit()

        @Property(str, notify=aiSettingsChanged)
        def llmModel(self):
            return self._llm_model

        @llmModel.setter
        def llmModel(self, value):
            self._llm_model = str(value).strip() or "qwen2.5:7b"
            self.aiSettingsChanged.emit()

        @Property(str, notify=aiSettingsChanged)
        def llmModelRefine(self):
            return self._llm_model_refine

        @llmModelRefine.setter
        def llmModelRefine(self, value):
            self._llm_model_refine = str(value).strip()
            self.aiSettingsChanged.emit()

        @Property(str, notify=aiSettingsChanged)
        def llmModelTranslate(self):
            return self._llm_model_translate

        @llmModelTranslate.setter
        def llmModelTranslate(self, value):
            self._llm_model_translate = str(value).strip()
            self.aiSettingsChanged.emit()

        @Property(str, notify=aiSettingsChanged)
        def llmModelFit(self):
            return self._llm_model_fit

        @llmModelFit.setter
        def llmModelFit(self, value):
            self._llm_model_fit = str(value).strip()
            self.aiSettingsChanged.emit()

        @Property(int, notify=aiSettingsChanged)
        def llmConcurrency(self):
            return self._llm_concurrency

        @llmConcurrency.setter
        def llmConcurrency(self, value):
            self._llm_concurrency = int(value)
            self.aiSettingsChanged.emit()

        @Property(int, notify=aiSettingsChanged)
        def llmTimeoutS(self):
            return self._llm_timeout_s

        @llmTimeoutS.setter
        def llmTimeoutS(self, value):
            self._llm_timeout_s = int(value)
            self.aiSettingsChanged.emit()

        @Property(int, notify=aiSettingsChanged)
        def llmBatchSize(self):
            return self._llm_batch_size

        @llmBatchSize.setter
        def llmBatchSize(self, value):
            self._llm_batch_size = int(value)
            self.aiSettingsChanged.emit()

        # NOTIFY (not constant like the real one) so a scenario can flip
        # faster-whisper availability and watch the combo rebuild.
        @Property("QVariantList", notify=aiSettingsChanged)
        def asrBackends(self):
            return list(self._asr_backends)

        @Property(str, notify=aiSettingsChanged)
        def asrBackend(self):
            return self._asr_backend

        @asrBackend.setter
        def asrBackend(self, value):
            self._asr_backend = str(value)
            self.aiSettingsChanged.emit()

        @Property(str, notify=aiSettingsChanged)
        def asrBackendNote(self):
            return self._asr_backend_note

        @Property(bool, notify=aiSettingsChanged)
        def asrCloudFallback(self):
            return self._asr_cloud_fallback

        @asrCloudFallback.setter
        def asrCloudFallback(self, value):
            self._asr_cloud_fallback = bool(value)
            self.aiSettingsChanged.emit()

        @Property(str, notify=aiSettingsChanged)
        def asrModel(self):
            return self._asr_model

        @asrModel.setter
        def asrModel(self, value):
            self._asr_model = str(value)
            self.aiSettingsChanged.emit()

        @Property(str, notify=aiSettingsChanged)
        def diarizationDevice(self):
            return self._diarization_device

        @diarizationDevice.setter
        def diarizationDevice(self, value):
            self._diarization_device = str(value)
            self.aiSettingsChanged.emit()

        @Property("QVariantList", notify=aiSettingsChanged)
        def audiocppAvailableVariants(self):
            return list(self._audiocpp_variants)

        @Property("QVariantList", notify=audioModelsChanged)
        def audioModels(self):
            return [
                dict(row, busy=row["id"] == self._audio_model_busy_id)
                for row in self._audio_models
            ]

        @Property(str, notify=audioModelsChanged)
        def audioModelBusyId(self):
            return self._audio_model_busy_id

        @Property(str, notify=audioModelsChanged)
        def audioModelStatus(self):
            return self._audio_model_status

        @Property(float, notify=audioModelsChanged)
        def audioModelProgress(self):
            return 0.5 if self._audio_model_busy_id else 0.0

        @Slot(str, result=bool)
        def downloadAudioModel(self, model_id):
            self.audio_model_calls.append("download:" + model_id)
            return True

        @Slot(str, result=bool)
        def removeAudioModel(self, model_id):
            self.audio_model_calls.append("remove:" + model_id)
            return True

        @Property("QVariantMap", notify=ffmpegRuntimeChanged)
        def ffmpegRuntimeStatus(self):
            return dict(self._ffmpeg_status)

        @Property(bool, notify=ffmpegRuntimeChanged)
        def ffmpegRuntimeBusy(self):
            return self._ffmpeg_busy

        @Property(float, notify=ffmpegRuntimeChanged)
        def ffmpegRuntimeProgress(self):
            return 0.5 if self._ffmpeg_busy else 0.0

        @Property(str, notify=ffmpegRuntimeChanged)
        def ffmpegRuntimeMessage(self):
            return self._ffmpeg_message

        def set_ffmpeg_status(self, **changes):
            self._ffmpeg_status.update(changes)
            self.ffmpegRuntimeChanged.emit()

        @Slot(result=bool)
        def installFfmpegRuntime(self):
            self.ffmpeg_calls.append("install")
            return True

        @Slot(result=bool)
        def removeFfmpegRuntime(self):
            self.ffmpeg_calls.append("remove")
            return True

        @Slot()
        def refreshFfmpegRuntimeStatus(self):
            self.ffmpeg_calls.append("refresh")

        @Property(str, notify=aiSettingsChanged)
        def asrSetupHint(self):
            return self._asr_setup_hint

        @Property(str, notify=aiSettingsChanged)
        def whisperCppRuntimeNote(self):
            return self._whisper_cpp_runtime_note

        @Slot()
        def refreshAsrRuntimeStatus(self):
            self.asr_refresh_calls += 1

        def _append_cloned(self, name):
            for group in self._voices:
                if group["label"] == "Đã sao chép":
                    group["voices"].append({"id": name, "label": name})
                    return
            self._voices.append({
                "label": "Đã sao chép",
                "voices": [{"id": name, "label": name}],
            })


    class FakePlayback(QObject):
        \"\"\"PlaybackController's QML surface, recording what got played.\"\"\"

        def __init__(self):
            super().__init__()
            self.played = []

        @Slot(str)
        def play(self, path):
            self.played.append(str(path))

        @Slot()
        def stop(self):
            pass

        @Slot()
        def pause(self):
            pass

        @Slot()
        def resume(self):
            pass


    class BareController(QObject):
        # No QML surface at all - the REAL controller while importDocument
        # is still missing. Drives QML's typeof-guard (never crash, show the
        # error label instead); undefined property reads are falsy in QML.

        # create_app reads appliedLanguage (translator install), connects
        # languageChanged (live language swap), and wires the temp-file
        # replay player (attach_file_playback) off any controller.
        appliedLanguage = "vi"
        languageChanged = Signal()

        def attach_file_playback(self, playback) -> None:
            self.file_playback = playback

        pass


    # Hang diagnostics: dump every thread's stack to stderr shortly before
    # the parent's 120 s subprocess timeout kills this process.
    faulthandler.dump_traceback_later(105, exit=False)

    results = {}
    for scenario in scenarios:
        print(f"[driver] scenario {scenario}", file=sys.stderr, flush=True)
        # Per-scenario workspace under the shared tmp: settings/WAV
        # writes stay isolated even though the group shares one
        # process (and therefore one QGuiApplication/engine launch).
        tmp = tmp_root / scenario
        tmp.mkdir(parents=True, exist_ok=True)
        controller = (
            BareController() if scenario == "para_import_guard" else FakeController()
        )
        playback = FakePlayback()
        bridge = ShellBridge(settings_dir=tmp, detector=lambda: "SMOKE NOTE")
        # The engine note is deferred by design (startup perf): resolve the
        # injected fake probe up front, as run_gui's singleShot would.
        bridge.resolve_engine_note()

        # stream_group (cancel / error-recover / oversize import) and
        # stream_cross_tab swap the fake controller for the REAL AppController: TTSEngine over a
        # fake-at-the-SDK-layer (generator infer_stream) + a real InferenceWorker
        # thread + a REAL StreamPlaybackController whose audio seam is faked (its
        # own duck-typed sink contract, mirroring tests/unit/test_controller.py's
        # FakeSink — no QtMultimedia construction happens offscreen).
        if scenario in ("stream_group", "stream_cross_tab"):
            import time

            from vienetts_app.core.engine import TTSEngine
            from vienetts_app.ui.controller import AppController
            from vienetts_app.workers.inference_worker import InferenceWorker

            chunk_delay_ms = {"stream_group": 30, "stream_cross_tab": 40}[scenario]

            class StreamVieneu:
                \"\"\"FakeVieneu subset with a GENERATOR infer_stream (spike §0).\"\"\"

                sample_rate = 48_000
                backend = "onnx"

                def __init__(self):
                    self.infer_stream_calls = []
                    # stream_error_recover arms this for ONE mid-stream failure;
                    # every other call (and scenario) streams normally.
                    self.fail_next = False

                def infer_stream(self, text, voice=None, temperature=None, **kw):
                    self.infer_stream_calls.append(
                        {"text": str(text), "voice": voice, "temperature": temperature}
                    )
                    if self.fail_next:
                        self.fail_next = False
                        if chunk_delay_ms:
                            time.sleep(chunk_delay_ms / 1000)
                        yield np.full(2400, 0.05, dtype=np.float32)
                        raise RuntimeError("boom-session-1: simulated SDK failure")
                    # Deterministic amplitudes → deterministic peak envelope.
                    for amp in (0.05, 0.5, 0.9):
                        if chunk_delay_ms:
                            time.sleep(chunk_delay_ms / 1000)
                        yield np.full(2400, amp, dtype=np.float32)

                def close(self):
                    pass

            class StreamSink:
                \"\"\"QAudioSink duck-type per StreamPlaybackController's contract.\"\"\"

                def __init__(self):
                    self.state_name = "StoppedState"

                def start(self, io):
                    self.state_name = "ActiveState"

                def stop(self):
                    self.state_name = "StoppedState"

                def state(self):
                    return self.state_name

            stream_sdk = StreamVieneu()
            # Capture the sink instance StreamPlaybackController builds so the
            # cancel scenarios can assert the AUDIO path hard-stopped too.
            sink_holder = {}

            def _capturing_sink(fmt):
                sink = StreamSink()
                sink_holder["sink"] = sink
                return sink

            controller = AppController(
                bg_runner=run_sync,
                data_dir=tmp,
                engine_factory=lambda **kwargs: TTSEngine(factory=lambda **kw: stream_sdk),
                worker_factory=lambda engine: InferenceWorker(engine),
                stream_playback_factory=lambda: StreamPlaybackController(
                    sink_factory=_capturing_sink,
                    format_factory=lambda: object(),  # shape unused by the fake sink
                ),
            )
            # Pin live mode: these scenarios assert live-session behavior and
            # predate the silent default.
            controller.livePreview = True
            # Keep quick exports inside tmp (settings default falls back to ~/Music).

        # para_batch drives the queue card through a recording fake so the
        # scenario pins QML WIRING (bindings, routing, enabled states), not
        # controller behavior (that is unit-covered in test_batch_controller).
        # surface_profile_bindings needs it too: the shared picker re-seeds the
        # batch run's voice on a profile switch, and that push is QML wiring.
        batch_factory = None
        if scenario in ("para_group", "surface_profile_bindings"):

            class FakeBatch(QObject):
                # Recording stand-in for BatchFileController's QML surface.
                itemsChanged = Signal()
                itemCountChanged = Signal()
                runningChanged = Signal()
                progressChanged = Signal()
                currentIndexChanged = Signal()
                runAllDoneChanged = Signal()
                runAllTotalChanged = Signal()
                errorTextChanged = Signal()
                renderVoiceChanged = Signal()
                playingIndexChanged = Signal()
                hasPendingChanged = Signal()

                def __init__(self):
                    super().__init__()
                    self._items = []
                    self._item_model = DictListModel(ITEM_ROLES, key="uid", parent=self)
                    self.added: list[list[str]] = []
                    self.removed: list[int] = []
                    self.ran = 0
                    self.cancelled = 0
                    self._render_voice = ""

                @Property("QVariantList", notify=itemsChanged)
                def items(self):
                    return self._items

                @items.setter
                def items(self, value):
                    count = len(self._items)
                    self._items = value
                    self._item_model.sync(value)
                    self.itemsChanged.emit()
                    if len(value) != count:
                        self.itemCountChanged.emit()
                    # Mirror the real controller's _flush_items: hasPending is
                    # computed, so its NOTIFY must fire alongside itemsChanged
                    # or dependent bindings (runAllButton.enabled) never refresh.
                    self.hasPendingChanged.emit()

                @Property(QObject, constant=True)
                def itemModel(self):
                    return self._item_model

                @Property(int, notify=itemCountChanged)
                def itemCount(self):
                    return len(self._items)

                @Property(bool, notify=runningChanged)
                def running(self):
                    return False

                @Property(bool, notify=hasPendingChanged)
                def hasPending(self):
                    return any(i["status"] == "pending" for i in self._items)

                @Property(float, notify=progressChanged)
                def progress(self):
                    return 0.5

                @Property(int, notify=currentIndexChanged)
                def currentIndex(self):
                    return 0

                @Property(int, notify=runAllDoneChanged)
                def runAllDone(self):
                    return 1

                @Property(int, notify=runAllTotalChanged)
                def runAllTotal(self):
                    return 2

                @Property(str, notify=errorTextChanged)
                def errorText(self):
                    return ""

                @Property(str, notify=renderVoiceChanged)
                def renderVoice(self):
                    return self._render_voice

                @renderVoice.setter
                def renderVoice(self, value):
                    self._render_voice = str(value)
                    self.renderVoiceChanged.emit()

                @Property(int, notify=playingIndexChanged)
                def playingIndex(self):
                    return -1

                @Slot(list)
                def addFiles(self, paths):
                    self.added.append([str(p) for p in paths])

                @Slot(int)
                def removeItem(self, index):
                    self.removed.append(int(index))

                @Slot()
                def clearFinished(self):
                    pass

                @Slot()
                def runAll(self):
                    self.ran += 1

                @Slot()
                def cancel(self):
                    self.cancelled += 1

                @Slot(int)
                def playItem(self, index):
                    pass

                @Slot()
                def stopPlay(self):
                    pass

                @Slot(int, result=bool)
                def showInFolder(self, index):
                    return True

            fake_batch = FakeBatch()
            batch_factory = lambda _controller: fake_batch

        # srt_surface drives SubtitleCard through a recording fake so the
        # scenario pins QML WIRING: the `subtitleController` context property
        # must win over AppCard's own `subtitle` header string (reading
        # `subtitle` inside the card resolves the STRING, so .loaded/.cues
        # would silently evaluate to undefined).
        subtitle_factory = None
        if scenario == "para_group":

            class FakeSubtitle(QObject):
                \"\"\"Recording stand-in for SubtitleController's QML surface.\"\"\"

                loadedChanged = Signal()
                cuesChanged = Signal()
                activeCueChanged = Signal()
                renderingChanged = Signal()
                renderedChanged = Signal()
                exportingChanged = Signal()
                errorTextChanged = Signal()
                hintTextChanged = Signal()
                noticeLevelChanged = Signal()
                statsChanged = Signal()
                renderProgressChanged = Signal()
                playerStateChanged = Signal()
                modeChanged = Signal()
                rateCapChanged = Signal()
                maxGapMsChanged = Signal()
                offsetMsChanged = Signal()
                mergeSentencesChanged = Signal()
                voiceChanged = Signal()
                exportFinished = Signal(str, str)
                videoChanged = Signal()
                videoSeekRequested = Signal(int)
                videoReleaseRequested = Signal()
                positionMsChanged = Signal()
                durationChanged = Signal()
                speakersChanged = Signal()
                aiBusyChanged = Signal()
                aiProgressChanged = Signal()
                staleChanged = Signal()
                projectsChanged = Signal()
                pendingInvalidationChanged = Signal()
                renderInvalidationRequested = Signal(str, str)
                llmGlossaryChanged = Signal()

                def __init__(self):
                    super().__init__()
                    self._loaded = True
                    self.imported = []
                    self.ai_calls = []
                    self.speaker_calls = []
                    self._llm_glossary = "Minh -> Minh"
                    self.glossary_calls = []
                    self._rendering = False
                    self._rendered = True
                    self._exporting = False
                    self._stale = False
                    self._active_cue = -1
                    self._voice = ""
                    self._rate_cap = 1.5
                    self._has_video = True
                    self._video_path = "/tmp/demo_video.mp4"
                    self._video_name = "demo_video.mp4"
                    self._position_ms = 0
                    self._duration_ms = 100000
                    self._video_mix_mode = "replace"
                    self._video_bg_gain_db = -16.0
                    self._embed_subtitles = True
                    self._subtitle_embed_mode = "soft"
                    self._soft_subtitles_supported = True
                    self._speakers = [
                        {
                            "id": "SPEAKER_01",
                            "label": "SPEAKER_01",
                            "cueCount": 25,
                            "voice": "Binh",
                        },
                        {
                            "id": "SPEAKER_02",
                            "label": "SPEAKER_02",
                            "cueCount": 25,
                            "voice": "Tuyen",
                        },
                    ]
                    self._ai_busy = False
                    self._error_text = ""
                    self._notice_level = "info"
                    self._hint_text = ""
                    self.clear_notice_calls = 0
                    self._ai_stage_text = ""
                    self._ai_progress = 0.0
                    # Task 5.2: every dock/panel action must be clicked once and
                    # observed here.
                    self.action_calls = {}
                    self._projects = [
                        {"id": "proj_a", "title": "Dự án A", "active": False, "cueCount": 3},
                        {"id": "proj_b", "title": "Dự án B", "active": True, "cueCount": 5},
                    ]
                    self.rate_cap_sets = []
                    self.cancel_render_calls = 0
                    self.cancel_export_calls = 0
                    self.seek_calls = []
                    # 50 rows so follow-scroll has somewhere to scroll to.
                    self._cues = [
                        {
                            "index": i + 1,
                            "startMs": i * 2000,
                            "endMs": i * 2000 + 1500,
                            "startLabel": "00:00:00,000",
                            "endLabel": "00:00:01,500",
                            "text": f"Câu phụ đề số {i + 1}",
                            "speaker": "SPEAKER_01" if i % 2 == 0 else "SPEAKER_02",
                            "voice": "Binh" if i % 2 == 0 else "Tuyen",
                        }
                        for i in range(50)
                    ]
                    self._cue_model = DictListModel(CUE_ROLES, key="index", parent=self)
                    self._cue_model.sync(self._cues)

                @Property(QObject, constant=True)
                def cueModel(self):
                    return self._cue_model

                @Property(bool, notify=loadedChanged)
                def loaded(self):
                    return self._loaded

                @loaded.setter
                def loaded(self, value):
                    if bool(value) != self._loaded:
                        self._loaded = bool(value)
                        self.loadedChanged.emit()

                @Property(bool, notify=renderingChanged)
                def rendering(self):
                    return self._rendering

                @rendering.setter
                def rendering(self, value):
                    if bool(value) != self._rendering:
                        self._rendering = bool(value)
                        self.renderingChanged.emit()

                @Property(bool, notify=renderedChanged)
                def rendered(self):
                    return self._rendered

                @rendered.setter
                def rendered(self, value):
                    if bool(value) != self._rendered:
                        self._rendered = bool(value)
                        self.renderedChanged.emit()

                @Property(bool, notify=exportingChanged)
                def exporting(self):
                    return self._exporting

                @exporting.setter
                def exporting(self, value):
                    if bool(value) != self._exporting:
                        self._exporting = bool(value)
                        self.exportingChanged.emit()

                @Property("QVariantList", notify=cuesChanged)
                def cues(self):
                    return self._cues

                @Property(int, notify=activeCueChanged)
                def activeCue(self):
                    return self._active_cue

                @activeCue.setter
                def activeCue(self, value):
                    if int(value) != self._active_cue:
                        self._active_cue = int(value)
                        self.activeCueChanged.emit()

                @Property(str, notify=errorTextChanged)
                def errorText(self):
                    return self._error_text

                @Property(str, notify=hintTextChanged)
                def hintText(self):
                    return self._hint_text

                @hintText.setter
                def hintText(self, value):
                    self._hint_text = str(value)
                    self.hintTextChanged.emit()

                @Property(str, notify=noticeLevelChanged)
                def noticeLevel(self):
                    return self._notice_level

                @Slot()
                def clearNotice(self):
                    self.clear_notice_calls += 1
                    self._error_text = ""
                    self._notice_level = "info"
                    self.errorTextChanged.emit()
                    self.noticeLevelChanged.emit()

                @Property(str, notify=statsChanged)
                def statsSummary(self):
                    return "50 phụ đề"

                @Property(float, notify=renderProgressChanged)
                def renderProgress(self):
                    return 0.0

                @Property(float, notify=exportingChanged)
                def exportProgress(self):
                    return 0.0

                @Property(str, notify=playerStateChanged)
                def playerState(self):
                    return "stopped"

                @Property(str, notify=modeChanged)
                def mode(self):
                    return "dub"

                def _get_rate_cap(self):
                    return self._rate_cap

                def _set_rate_cap(self, value):
                    # Every write is a full dub-plan rebuild in the real
                    # controller: the slider must write once per gesture.
                    self.rate_cap_sets.append(round(float(value), 2))
                    if float(value) != self._rate_cap:
                        self._rate_cap = float(value)
                        self.rateCapChanged.emit()

                rateCap = Property(float, _get_rate_cap, _set_rate_cap, notify=rateCapChanged)

                @Property(int, notify=maxGapMsChanged)
                def maxGapMs(self):
                    return 0

                @Property(int, notify=offsetMsChanged)
                def offsetMs(self):
                    return 0

                @Property(bool, notify=mergeSentencesChanged)
                def mergeSentences(self):
                    return False

                @Property(str, notify=voiceChanged)
                def voice(self):
                    return self._voice

                @voice.setter
                def voice(self, value):
                    self._voice = str(value or "")

                def _record(self, name):
                    self.action_calls[name] = self.action_calls.get(name, 0) + 1

                @Slot(str, result=bool)
                def importSrt(self, path):
                    self.imported.append(("srt", path))
                    return True

                @Slot()
                def render(self):
                    self._record("render")
                    pass

                @Slot()
                def cancelRender(self):
                    self.cancel_render_calls += 1
                    self._record("cancelRender")

                @Slot()
                def play(self):
                    self._record("play")
                    pass

                @Slot()
                def pause(self):
                    pass

                @Slot()
                def resume(self):
                    pass

                @Slot()
                def stopPlay(self):
                    pass

                @Slot(int)
                def seekToCue(self, index):
                    idx = int(index)
                    self.seek_calls.append(idx)
                    if 0 <= idx < len(self._cues) and self._has_video:
                        target_ms = int(self._cues[idx]["startMs"])
                        self._position_ms = target_ms
                        self.positionMsChanged.emit()
                        self.videoSeekRequested.emit(target_ms)

                @Slot(int, result=int)
                def cueIndexAt(self, ms):
                    # The real controller bisects; a scan of 50 rows is fine here.
                    pos = int(ms)
                    for i, cue in enumerate(self._cues):
                        if cue["startMs"] <= pos < cue["endMs"]:
                            return i
                    return -1

                @Slot(int)
                def seek(self, ms):
                    self._position_ms = int(ms)
                    self.positionMsChanged.emit()

                @Slot()
                def notifyVideoPreviewPlaying(self):
                    self._record("notifyVideoPreviewPlaying")

                @Slot(int)
                def syncActiveCueFromVideo(self, ms):
                    self._position_ms = int(ms)
                    self.positionMsChanged.emit()

                @Slot(str, result=str)
                def exportTrack(self, dest_dir):
                    self._record("exportTrack")
                    return ""

                @Slot(str, result=str)
                def exportSrt(self, dest_dir):
                    self._record("exportSrt")
                    return ""

                @Slot(str, result=str)
                def exportVideo(self, dest_dir):
                    self._record("exportVideo")
                    return ""

                @Property(bool, notify=videoChanged)
                def hasVideo(self):
                    return self._has_video

                @Property(str, notify=videoChanged)
                def videoPath(self):
                    return self._video_path if self._has_video else ""

                @Property(str, notify=videoChanged)
                def videoUrl(self):
                    return (
                        QUrl.fromLocalFile(self._video_path).toString()
                        if (self._has_video and self._video_path)
                        else ""
                    )

                @Property(int, notify=positionMsChanged)
                def positionMs(self):
                    return self._position_ms

                @Property(int, notify=durationChanged)
                def durationMs(self):
                    return self._duration_ms

                @Property(str, notify=videoChanged)
                def videoName(self):
                    return self._video_name

                @Property(str, notify=videoChanged)
                def videoMixMode(self):
                    return self._video_mix_mode

                @videoMixMode.setter
                def videoMixMode(self, value):
                    self._video_mix_mode = str(value or "replace")
                    self.videoChanged.emit()

                @Property(float, notify=videoChanged)
                def videoBgGainDb(self):
                    return self._video_bg_gain_db

                @videoBgGainDb.setter
                def videoBgGainDb(self, value):
                    self._video_bg_gain_db = float(value)
                    self.videoChanged.emit()

                @Property(bool, notify=videoChanged)
                def embedSubtitles(self):
                    return self._embed_subtitles

                @embedSubtitles.setter
                def embedSubtitles(self, value):
                    self._embed_subtitles = bool(value)
                    self.videoChanged.emit()

                @Property(str, notify=videoChanged)
                def subtitleEmbedMode(self):
                    return self._subtitle_embed_mode

                @subtitleEmbedMode.setter
                def subtitleEmbedMode(self, value):
                    self._subtitle_embed_mode = "burn" if value == "burn" else "soft"
                    self.videoChanged.emit()

                @Property(bool, notify=videoChanged)
                def softSubtitlesSupported(self):
                    return self._soft_subtitles_supported

                @Property("QVariantList", notify=speakersChanged)
                def speakers(self):
                    return self._speakers

                @Property("QVariantList", notify=speakersChanged)
                def profileLanguages(self):
                    return [
                        {"code": "vi", "label": "Tiếng Việt", "isAuto": False},
                        {"code": "en", "label": "English", "isAuto": False},
                    ]

                @Property(bool, notify=speakersChanged)
                def hasSpeakers(self):
                    return len(self._speakers) > 0

                @Property(bool, notify=aiBusyChanged)
                def aiBusy(self):
                    return self._ai_busy

                @Property(str, notify=aiBusyChanged)
                def aiStageText(self):
                    return self._ai_stage_text

                @Property(float, notify=aiProgressChanged)
                def aiProgress(self):
                    return self._ai_progress

                @Property(bool, notify=renderedChanged)
                def canExportTrack(self):
                    return self._rendered

                @Property(bool, notify=renderedChanged)
                def canExportSrt(self):
                    return self._rendered

                @Property(str, notify=renderedChanged)
                def exportBlockedReason(self):
                    return "" if self._rendered else "Chưa có bản lồng tiếng để xuất."

                @Property(bool, notify=staleChanged)
                def renderStale(self):
                    return self._stale

                @Property(str, notify=staleChanged)
                def renderStaleReason(self):
                    return "Bản lồng tiếng không còn khớp." if self._stale else ""

                @Property(int, notify=projectsChanged)
                def projectCount(self):
                    return len(self._projects)

                @Property("QVariantList", notify=projectsChanged)
                def projects(self):
                    return self._projects

                @Property(bool, notify=pendingInvalidationChanged)
                def invalidationPending(self):
                    return False

                @Property(str, notify=pendingInvalidationChanged)
                def invalidationMessage(self):
                    return ""

                @Slot(str, result=bool)
                def openProject(self, project_id):
                    self._record("openProject")
                    self.opened_project = project_id
                    return True

                @Slot(str, result=bool)
                def removeProject(self, project_id):
                    self._record("removeProject")
                    self.removed_project = project_id
                    return True

                @Slot()
                def clear(self):
                    self._record("clear")

                @Slot()
                def cancelExport(self):
                    self.cancel_export_calls += 1
                    self._record("cancelExport")

                @Slot()
                def confirmRenderInvalidation(self):
                    pass

                @Slot()
                def rejectRenderInvalidation(self):
                    pass

                @Slot()
                def refreshProjects(self):
                    pass

                @Slot(str, result=bool)
                def importVideo(self, path):
                    self.imported.append(("video", path))
                    return True

                @Slot()
                def clearVideo(self):
                    self._record("clearVideo")
                    self._has_video = False
                    self.videoChanged.emit()

                @Slot(bool, result=bool)
                def transcribeVideo(self, with_diarization=True):
                    self._record("transcribeVideo")
                    return True

                @Slot(result=bool)
                def runDiarization(self):
                    self._record("runDiarization")
                    return True

                @Slot(str, str, result=bool)
                def setSpeakerVoice(self, speaker, voice_key):
                    self.speaker_calls.append((speaker, voice_key))
                    return True

                @Slot(int, str, str, result=bool)
                @Slot(int, str, result=bool)
                def updateCue(self, index, text, speaker=""):
                    self._record("updateCue")
                    return True

                @Slot(str, result=bool)
                def playSpeakerSample(self, speaker):
                    self._record("playSpeakerSample")
                    return True

                @Slot(str, result=bool)
                def cloneSpeakerFromVideo(self, speaker):
                    self._record("cloneSpeakerFromVideo")
                    return True

                @Slot(str, str, result=bool)
                def refineWithLlm(self, task="refine_asr", target_language=""):
                    self.ai_calls.append((task, target_language))
                    return True

                @Slot()
                def cancelAiTask(self):
                    self._record("cancelAiTask")

                @Property(str, notify=llmGlossaryChanged)
                def llmGlossary(self):
                    return self._llm_glossary

                @Slot(str)
                def setLlmGlossary(self, text):
                    self._llm_glossary = str(text)
                    self.glossary_calls.append(self._llm_glossary)
                    self.llmGlossaryChanged.emit()

            fake_subtitle = FakeSubtitle()
            subtitle_factory = lambda _controller: fake_subtitle

        from vienetts_app.ui.audiobook_controller import AudiobookController

        app, engine = create_app(
            bridge_factory=lambda: bridge,
            controller_factory=lambda: controller,
            playback_factory=lambda: playback,
            # The audiobook studio rides along on the shared controller. The
            # para_import_guard scenario uses a BARE QObject controller (no
            # signals at all) — give it a bare audiobook object too; every other
            # scenario gets the real AudiobookController over the scenario tmp.
            audiobook_factory=(
                (lambda _controller: QObject())
                if scenario == "para_import_guard"
                else (lambda app_controller: AudiobookController(
                    app_controller, data_dir=tmp, bg_runner=run_sync,
                    persist_executor=SyncPersistExecutor(),
                ))
            ),
            batch_factory=batch_factory,
            subtitle_factory=subtitle_factory,
        )
        window = engine.rootObjects()[0]
        # Tabs incubate asynchronously after the first frame (perf 6.1).
        assert wait_for_tabs(app, window), "tab Loaders never became ready"


        def find(name):
            return window.findChildren(QObject, name)[0]


        # Tạo giọng đọc lookups are scoped to the createTab subtree: shared
        # objectNames (progressBar, errorLabel, …) exist once per tab page.
        # The compose ("text") and document ("paragraph") surfaces are modes
        # of the ONE create page (FR-3.2) sharing ONE dock, so the historic
        # paragraph/text scopes are both that page; scenarios still switch
        # the mode (setCreateMode("compose"|"document")) before mode-specific
        # reads, since a hidden mode's `visible` reads false.
        paragraph_tab = find("createTab")


        def pfind(name):
            return paragraph_tab.findChildren(QObject, name)[0]


        text_tab = paragraph_tab


        def tfind(name):
            return text_tab.findChildren(QObject, name)[0]


        # Cloning-tab lookups, same scoping rule: shared objectNames (progressBar,
        # errorLabel) exist once per instantiated tab. The cloning studio is
        # Loader-deferred (bead oey): resolve the item at USE time — every
        # cloning scenario navigates to the tab before looking inside it.
        def cloning_tab():
            return find("cloningTab")


        def cfind(name):
            return cloning_tab().findChildren(QObject, name)[0]


        def subtitles_tab():
            return find("subtitlesTab")


        def sfind(name):
            return subtitles_tab().findChildren(QObject, name)[0]


        def item_walk(root):
            # All QQuickItems in the VISUAL tree. Repeater delegates are incubated
            # objects: they get a visual parent but NO QObject parent in the scene's
            # QObject tree, so findChildren(QObject, name) cannot see them at any
            # level — only a childItems() walk finds them.
            out, stack = [], [root]
            while stack:
                it = stack.pop()
                out.append(it)
                stack.extend(it.childItems())
            return out


        window_items = window.property("contentItem")  # ApplicationWindow root


        def ifind(name):
            # Visual-tree lookup for Repeater delegate items (e.g. clonedVoiceName).
            return [i for i in item_walk(window_items) if i.objectName() == name]


        def click_item(item):
            # Delegate wrappers come back QQuickItem-typed even for Controls;
            # click() lives on the runtime metaObject, so invoke it dynamically.
            return QMetaObject.invokeMethod(item, "click")


        def activate_item(item, index):
            # ComboBox.activate() is QML-side (not in the metaObject we see from
            # Python), but the underlying `activated` signal IS bound — emitting
            # it fires the QML onActivated handler exactly like user selection.
            item.activated.emit(int(index))


        def settings_section(section_id):
            # Cài đặt shows ONE section at a time (FR-4.2): every section stays
            # instantiated, but a control in an unselected section reads
            # visible == false. Select the section (and clear the filter) first.
            tab = find("settingsTab")
            tab.findChildren(QObject, "settingsFilterField")[0].setProperty("text", "")
            tab.setProperty("currentSection", section_id)
            app.processEvents()
            return tab


        def settings_disclosure(toggle_name):
            # A "Nâng cao" row: the header button carries the tested name; its
            # parent (SettingsDisclosure) owns `expanded`.
            header = find("settingsTab").findChildren(QObject, toggle_name)[0]
            return header, header.parentItem()


        def settings_expand(toggle_name, expanded=True):
            # Click the header until the row is in the wanted state.
            header, row = settings_disclosure(toggle_name)
            if bool(row.property("expanded")) != expanded:
                click_item(header)
                app.processEvents()
            return bool(row.property("expanded"))


        def qjs_to_py(value):
            # QML `property var` reads come back as QJSValue wrappers.
            return value.toVariant() if hasattr(value, "toVariant") else value


        def wait_ms(ms):
            # Timer-driven toasts need the event loop to tick.
            for _ in range(ms // 50):
                QThread.msleep(50)
                app.processEvents()


        def settle():
            # Qt.callLater (the Qwen-setup dialog's deferred open) runs on the
            # next event-loop pass: a few pumps settle it deterministically,
            # no fixed 150 ms sleep needed.
            for _ in range(4):
                app.processEvents()
                QThread.msleep(5)


        def wait_for(predicate, timeout_ms=10000, pump=25):
            # Cross-thread signals (worker → controller) are queued: pump the
            # loop until predicate() holds or the deadline passes.
            waited = 0
            while waited < timeout_ms:
                app.processEvents()
                if predicate():
                    return True
                QThread.msleep(pump)
                waited += pump
            return False


        out = {"scenario": scenario}

        if scenario == "text_group":
            names = {o.objectName() for o in window.findChildren(QObject)}
            required = {
                "createTab", "textEditor", "voicePicker", "generateButton", "progressBar",
                "busyLabel", "cancelButton", "playButton", "exportButton",
                "quickExportButton", "errorLabel", "toastLabel", "waveformIndicator",
                "artifactPlaybackState",
            }
            out["missing"] = sorted(required - names)
            picker = find("voicePicker")
            flat = qjs_to_py(picker.property("flatModel"))
            out["flat_ids"] = [row["id"] for row in flat]
            out["flat_labels"] = [row["label"] for row in flat]
            out["current_index"] = picker.property("currentIndex")
            out["selected_voice"] = picker.property("selectedVoice")

            # ── FR-2.3 / AC-3: the Text tab adopts the pinned TransportDock ──
            # Every control of the removed "Giọng đọc & Điều khiển" card lives
            # on in the dock, exactly once inside the Text subtree.
            dock_names = (
                "createDock", "voicePicker", "generateButton", "cancelButton",
                "playButton", "exportButton", "quickExportButton", "saveAsButton",
                "exportDialog", "studioButton",
                "createLanguagePicker", "createActionHint", "longTextNotice",
                "busyLabel", "progressBar", "waveformIndicator", "playbackWaveform",
                "artifactPlaybackState",
            )
            out["text_dock_counts"] = {
                n: len(text_tab.findChildren(QObject, n)) for n in dock_names
            }
            out["text_dock_owner"] = all(
                bool(tfind("createDock").findChildren(QObject, n))
                for n in dock_names if n != "createDock"
            )
            old_title = "Giọng đọc & Điều khiển"
            out["old_card_title_visible"] = [
                i.objectName() for i in item_walk(text_tab)
                if i.isVisible() and old_title in (
                    str(i.property("text") or ""), str(i.property("title") or ""))
            ]

            text_editor = tfind("textEditor")
            text_generate = tfind("generateButton")
            text_page_flick = text_tab.findChildren(QObject, "pageScrollView")[0].property(
                "contentItem")

            def generate_on_screen():
                # Render once: layouts polish during the frame sync.
                window.grabWindow()
                app.processEvents()
                top_left = text_generate.mapToScene(QPointF(0, 0))
                status_top = find("statusBar").mapToScene(QPointF(0, 0)).y()
                return {
                    "visible": text_generate.isVisible(),
                    "left": top_left.x(),
                    "top": top_left.y(),
                    "right": top_left.x() + text_generate.width(),
                    "bottom": top_left.y() + text_generate.height(),
                    "status_top": status_top,
                    "scroll_y": text_page_flick.property("contentY"),
                    "editor_height": text_editor.height(),
                }

            out["window_size"] = [window.width(), window.height()]
            out["generate_on_screen_empty"] = generate_on_screen()
            long_text = "\\n\\n".join(
                f"Đoạn {k}: Xin chào, đây là một câu dài để lấp đầy trình soạn thảo."
                for k in range(80)
            )
            text_editor.setProperty("text", long_text)
            out["generate_on_screen_long"] = generate_on_screen()
            text_editor.setProperty("text", "")
            app.processEvents()

            # ── merged para_load: the same surface contract on the paragraph
            # subtree. Activate the tab first: its live labels/visibility
            # bindings only settle while the StackLayout sibling is current. ──
            bridge.setCreateMode("document")
            bridge.setCurrentTab("create")
            app.processEvents()
            para_names = {o.objectName() for o in paragraph_tab.findChildren(QObject)}
            para_names.add(paragraph_tab.objectName())
            para_required = {
                "createTab", "paragraphEditor", "importButton", "importDialog",
                "charCountLabel", "voicePicker", "generateButton", "progressBar",
                "cancelButton", "errorLabel", "playButton", "exportButton",
                # Streaming + notice surfaces (FR-4.4/FR-4.5/FR-4.6b): the shared
                # waveform and the banner hosting this tab's errorLabel.
                "waveformIndicator", "errorBanner", "srtKeepCheckbox", "artifactPlaybackState",
                # SynthesisBar → TransportDock (Tasks 2.2/2.4): the bar's whole
                # objectName contract survives, plus the dock's new pieces.
                "studioButton", "livePreviewToggle", "createActionHint",
                "longTextNotice", "playbackWaveform", "busyLabel",
                "exportDialog", "runAllButton", "batchCancelButton",
                "batchRunSummary", "createLanguagePicker", "quickExportButton",
                "saveAsButton", "exportMenuButton", "exportMenu",
                "createDock", "createInspector", "inspectorVoiceCard",
                "inspectorRunCard", "inspectorSpeedSlider", "inspectorPauseSlider",
            }
            para_picker = pfind("voicePicker")
            out["para"] = {
                "missing": sorted(para_required - para_names),
                "flat_ids": [
                    row["id"] for row in qjs_to_py(para_picker.property("flatModel"))
                ],
                "selected_voice": para_picker.property("selectedVoice"),
            }

            results["load"] = out
            out = {"scenario": "stream_bindings"}
            bridge.setCreateMode("compose")
            bridge.setCurrentTab("create")
            app.processEvents()
            # WaveformIndicator binding contract (FR-4.5): host flips controller
            # properties programmatically; QML picks them up via NOTIFY.
            wv = tfind("waveformIndicator")

            out["waveform_hidden_initially"] = not wv.property("visible")
            out["component_inactive_initially"] = not wv.property("active")
            out["level_initial"] = float(wv.property("level"))
            out["history_initial"] = int(wv.property("historyCount"))

            # Session live → host visibility flips AND the component mirrors
            # `active`; level changes roll into the bounded history.
            controller.streamActive = True
            controller.playbackState = "generating"
            app.processEvents()
            out["waveform_visible_during"] = bool(wv.property("visible"))
            out["component_active_during"] = bool(wv.property("active"))

            for value in (0.75, 0.4, 0.85):
                controller.streamLevel = value
                app.processEvents()
            out["level_bound_latest"] = float(wv.property("level"))
            out["history_after_pushes"] = int(wv.property("historyCount"))
            # Bar window stays capped at the declared barCount property.
            out["bar_count_declared"] = int(wv.property("barCount"))

            # Session end: history cleared back to baseline, hidden again.
            controller.streamActive = False
            controller.playbackState = "idle"
            app.processEvents()
            out["history_cleared_on_end"] = int(wv.property("historyCount"))
            out["waveform_hidden_after"] = not wv.property("visible")
            out["component_active_after"] = bool(wv.property("active"))

            # PlaybackWaveform binding contract: the overview owns the slot once
            # audio exists and no synthesis stream is live — including memory
            # replays (streamActive True AND replayActive True).
            pw = tfind("playbackWaveform")
            out["overview_hidden_without_audio"] = not pw.property("visible")

            controller.hasAudio = True
            controller.waveformEnvelope = [0.2, 0.5, 1.0, 0.4]
            controller.replayDurationMs = 12_000
            app.processEvents()
            out["overview_visible_with_audio"] = bool(pw.property("visible"))
            out["overview_bucket_count"] = int(pw.property("bucketCount"))

            # Live synthesis reclaims the slot for the rolling meter.
            controller.streamActive = True
            controller.playbackState = "generating"
            app.processEvents()
            out["overview_hidden_during_stream"] = not pw.property("visible")

            # Memory replay: meter hidden, overview live with a moving playhead.
            controller.replayActive = True
            controller.replayPosition = 0.25
            app.processEvents()
            out["overview_visible_during_replay"] = bool(pw.property("visible"))
            out["overview_active_during_replay"] = bool(pw.property("active"))
            out["meter_hidden_during_replay"] = not wv.property("visible")
            out["position_bound"] = float(pw.property("position"))

            # Replay end: overview stays (idle shape), playhead parked at 0.
            controller.replayActive = False
            controller.replayPosition = 0.0
            controller.streamActive = False
            controller.playbackState = "idle"
            app.processEvents()
            out["overview_visible_after_replay"] = bool(pw.property("visible"))
            out["overview_inactive_after_replay"] = not pw.property("active")
            controller.hasAudio = False
            app.processEvents()
            out["overview_hidden_after_audio_cleared"] = not pw.property("visible")

            # ── merged para_stream_bindings: the same programmatic flip over
            # the SAME WaveformIndicator.qml, scoped to the paragraph subtree.
            # Activate this tab first: while a StackLayout sibling owns
            # currentIndex, Qt defers `visible` binding updates inside the hidden
            # subtree — `active`/level history still update, so only visibility
            # reads need the active-tab state. ──
            bridge.setCreateMode("document")
            bridge.setCurrentTab("create")
            app.processEvents()
            pw = pfind("waveformIndicator")

            para_out = {
                "waveform_hidden_initially": not pw.property("visible"),
                "component_inactive_initially": not pw.property("active"),
                "history_initial": int(pw.property("historyCount")),
            }

            controller.streamActive = True
            controller.playbackState = "generating"
            app.processEvents()
            para_out["waveform_visible_during"] = bool(pw.property("visible"))
            para_out["component_active_during"] = bool(pw.property("active"))
            controller.streamLevel = 0.7
            app.processEvents()
            para_out["level_bound_latest"] = float(pw.property("level"))
            para_out["history_after_push"] = int(pw.property("historyCount"))

            controller.streamActive = False
            controller.playbackState = "idle"
            app.processEvents()
            para_out["history_cleared_on_end"] = int(pw.property("historyCount"))
            para_out["waveform_hidden_after"] = not pw.property("visible")

            out["para"] = para_out

            results["stream_bindings"] = out
            out = {"scenario": "error_flow"}
            bridge.setCreateMode("compose")
            bridge.setCurrentTab("create")
            app.processEvents()
            err = find("errorLabel")
            toast = find("toastLabel")

            out["error_hidden_initially"] = not err.property("visible")
            out["error_notice_tone"] = find("errorBanner").property("tone")

            controller.errorText = "Lỗi tổng hợp: không đủ bộ nhớ"
            app.processEvents()
            out["error_visible"] = err.property("visible")
            out["error_text"] = err.property("text")

            controller.errorText = ""
            app.processEvents()
            out["error_hidden_after_clear"] = not err.property("visible")

            out["toast_hidden_initially"] = not toast.property("visible")
            controller.cancelled.emit()
            app.processEvents()
            out["toast_visible_on_cancel"] = toast.property("visible")
            out["toast_text"] = toast.property("text")
            # Find and trigger the toast timer directly instead of sleeping 2.4s
            timers = toast.findChildren(QObject)
            for t in timers:
                if "Timer" in t.metaObject().className():
                    QMetaObject.invokeMethod(t, "stop")
                    toast.setProperty("visible", False)
                    break
            app.processEvents()
            out["toast_hidden_after_timeout"] = not toast.property("visible")

            results["error_flow"] = out
            out = {"scenario": "export_flow"}
            app.processEvents()
            quick = find("quickExportButton")
            export_btn = find("exportButton")
            play = find("playButton")

            out["export_disabled_without_audio"] = not export_btn.property("enabled")
            out["quick_disabled_without_audio"] = not quick.property("enabled")
            out["play_disabled_without_audio"] = not play.property("enabled")

            controller.hasAudio = True
            app.processEvents()
            out["export_enabled_with_audio"] = export_btn.property("enabled")
            out["quick_enabled_with_audio"] = quick.property("enabled")
            # Phát works straight after generation — no export prerequisite.
            out["play_enabled_with_audio"] = play.property("enabled")
            out["play_text"] = play.property("text")

            play.click()
            app.processEvents()
            out["replay_calls"] = controller.replay_calls
            out["stop_replay_calls"] = controller.stop_replay_calls
            out["playback_played"] = playback.played  # RAM replay never touches the file player

            quick.click()
            app.processEvents()
            out["export_calls"] = list(controller.export_calls)
            out["export_audio_calls"] = list(controller.export_audio_calls)
            path = controller.lastExportPath
            out["last_export_path"] = path
            out["wav_exists"] = Path(path).is_file()
            out["play_enabled_after"] = play.property("enabled")

            # Toggle: replayActive flips Phát → Dừng; the click now stops.
            controller.replayActive = True
            app.processEvents()
            out["stop_text"] = play.property("text")
            play.click()
            app.processEvents()
            out["stop_replay_calls_after_toggle"] = controller.stop_replay_calls

            results["export_flow"] = out
            out = {"scenario": "voice_picker_popup"}
            app.processEvents()
            picker = find("voicePicker")
            picker.setProperty(
                "flatModel",
                [
                    {"id": "", "label": "▸ Bắc"},
                    {"id": "adam_north", "label": "— Adam — Nam · Bắc · Ấm áp"},
                    {"id": "eva_north", "label": "— Eva — Nữ · Bắc · Rõ ràng"},
                    *[
                        {
                            "id": f"voice_{index}",
                            "label": f"— Giọng {index} — Trung tính · Tự nhiên",
                        }
                        for index in range(11)
                    ],
                    {"id": "", "label": "▸ Đã sao chép"},
                    {"id": "my_clone", "label": "— my_clone"},
                ],
            )
            picker.setProperty("currentIndex", 1)
            picker.setProperty("selectedVoice", "adam_north")
            app.processEvents()
            picker.window().show()
            wait_for(lambda: picker.window().isVisible())
            out["opened"] = QMetaObject.invokeMethod(picker, "openPopup")
            app.processEvents()
            out["popup_visible"] = picker.property("popupOpen")
            out["selected_voice_label"] = picker.property("selectedVoiceLabel")
            selected_before_filter = picker.property("selectedVoice")
            filters = picker.findChildren(QObject, "voicePickerFilter")
            out["filter_found"] = len(filters)
            out["filter_visible"] = bool(filters and filters[0].property("visible"))
            if filters:
                filters[0].setProperty("text", "Eva")
                app.processEvents()
            lists = picker.findChildren(QObject, "voicePickerList")
            rows = [
                item for item in item_walk(lists[0])
                if item.objectName() == "voicePickerRow"
            ] if lists else []
            # Task 6.1: VoicePicker filters voiceList.model via filteredModel
            # instead of collapsing non-matching rows to height: 0.
            out["filtered_total_rows"] = len(rows)
            out["filtered_zero_height_rows"] = sum(
                1 for row in rows if float(row.property("height")) <= 0
            )
            out["filtered_content_height"] = (
                float(lists[0].property("contentHeight")) if lists else -1.0
            )
            out["filtered_visible_rows"] = [
                str(row.property("rowLabel"))
                for row in rows
                if bool(row.property("visible"))
            ]
            out["selected_unchanged_after_filter"] = (
                picker.property("selectedVoice") == selected_before_filter
            )
            selectable_rows = [
                row
                for row in rows
                if bool(row.property("visible")) and not bool(row.property("isGroup"))
            ]
            out["rows_contained"] = bool(
                selectable_rows
                and all(
                    row.property("topPadding") + row.property("contentItem").height()
                    <= row.height()
                    for row in selectable_rows
                )
            )
            # Close (clears voicePickerFilter via onClosed) and reopen so
            # Adam is back in filteredModel before locating its audition button.
            QMetaObject.invokeMethod(picker, "closePopup")
            app.processEvents()
            out["closed_before_reopen"] = not picker.property("popupOpen")
            QMetaObject.invokeMethod(picker, "openPopup")
            app.processEvents()
            window.grabWindow()
            app.processEvents()
            buttons = [
                item for item in item_walk(lists[0])
                if item.objectName() == "voiceAuditionButton"
            ] if lists else []
            out["audition_button_count"] = len(buttons)
            # Buttons live inside row delegates; item_walk order is not
            # row order, so find the button whose row matches adam_north
            # and snapshot its scalar rowLabel (no C++ item kept across close).
            target = None
            target_label = ""
            for button in buttons:
                row = button.parent()
                while row is not None and row.objectName() != "voicePickerRow":
                    row = row.parent()
                label = str(row.property("rowLabel")) if row is not None else ""
                if "Adam" in label:
                    target = button
                    target_label = label
                    break
            out["audition_button_for_first_row"] = (
                target is not None and "Adam" in target_label
            )
            if target is not None:
                target.setProperty("visible", True)
                target.setProperty("enabled", True)
                app.processEvents()
                click_item(target)
                app.processEvents()
                out["audition_calls"] = list(controller.audition_calls)
                out["audition_state"] = controller.property("auditionState")
                out["audition_voice"] = controller.property("auditionVoiceId")
                out["popup_still_open"] = picker.property("popupOpen")
            # The audition click reopens the popup via onClosed; close
            # twice: first clears the guard-armed reopen, second sticks.
            QMetaObject.invokeMethod(picker, "closePopup")
            app.processEvents()
            QMetaObject.invokeMethod(picker, "closePopup")
            app.processEvents()
            out["closed"] = not picker.property("popupOpen")

            results["voice_picker_popup"] = out
            out = {"scenario": "para_import"}
            app.processEvents()
            bridge.setCreateMode("document")
            bridge.setCurrentTab("create")
            app.processEvents()
            expected = "Xin chào\\nThế giới"
            doc = tmp / "doc.txt"
            doc.write_text(expected, encoding="utf-8")

            # URL conversion exactly as importDialog would supply it: QUrl in,
            # decoded local path out (toLocalPath is the same helper the dialog
            # onAccepted uses).
            url = QUrl.fromLocalFile(str(doc))
            local = QMetaObject.invokeMethod(
                paragraph_tab, "toLocalPath", Q_RETURN_ARG("QVariant"), Q_ARG("QVariant", url)
            )
            out["local_path"] = local
            # Path-wrapped: toLocalPath() (a QUrl.toLocalFile round-trip)
            # normalizes to forward slashes; native str(Path) has backslashes
            # on Windows. Equal on every OS only through pathlib.
            out["local_path_matches"] = Path(str(local)) == doc

            # The dialog's onAccepted funnels into importPath — the tested seam
            # (QML function args are QVariant-typed in the metaobject).
            out["invoked"] = QMetaObject.invokeMethod(
                paragraph_tab, "importPath", Q_ARG("QVariant", local)
            )
            app.processEvents()

            editor = pfind("paragraphEditor")
            out["editor_text"] = editor.property("text")
            out["editor_matches"] = editor.property("text") == expected
            out["char_count_text"] = pfind("charCountLabel").property("text")
            out["char_count_expected"] = len(expected)
            out["import_calls"] = controller.import_calls
            out["generate_enabled_after"] = pfind("generateButton").property("enabled")
            out["error_hidden"] = not pfind("errorLabel").property("visible")

            # ── FR-1.5: the Paragraph clear is undoable, and the restore
            # reaches everything the editor text drives (char counter,
            # debounced word metrics, Generate enablement). ──
            from PySide6.QtGui import QKeyEvent

            card = editor.parentItem()
            while card is not None and card.property("metricWords") is None:
                card = card.parentItem()
            # The metrics debounce is 250 ms (DocumentEditorCard): wait for the
            # condition instead of sleeping a fixed 400 ms.
            wait_for(lambda: card.property("metricWords") not in (None, 0), 3000)
            out["words_before_clear"] = card.property("metricWords")
            click_item(pfind("paragraphClearButton"))
            wait_for(lambda: card.property("metricWords") == 0, 3000)
            out["clear_text"] = editor.property("text")
            out["clear_char_count"] = pfind("charCountLabel").property("text")
            out["clear_words"] = card.property("metricWords")
            out["clear_generate_enabled"] = pfind("generateButton").property("enabled")
            QCoreApplication.sendEvent(
                editor,
                QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier),
            )
            wait_for(lambda: card.property("metricWords") not in (None, 0), 3000)
            out["undo_text"] = editor.property("text")
            out["undo_char_count"] = pfind("charCountLabel").property("text")
            out["undo_words"] = card.property("metricWords")
            out["undo_generate_enabled"] = pfind("generateButton").property("enabled")
            results["para_import"] = out

        elif scenario == "generate_flow":
            editor = find("textEditor")
            generate = find("generateButton")
            progress = find("progressBar")
            cancel_btn = find("cancelButton")
            play = find("playButton")

            # ── FR-1.5: clearing the editor is undoable (Ctrl+Z restores) ──
            from PySide6.QtGui import QKeyEvent

            editor.setProperty("text", "Xin chào thế giới")
            app.processEvents()
            click_item(find("textClearButton"))
            app.processEvents()
            out["text_after_clear"] = editor.property("text")
            QCoreApplication.sendEvent(
                editor,
                QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier),
            )
            app.processEvents()
            out["text_after_undo"] = editor.property("text")

            # ── merged disabled_states: blank/whitespace gating runs FIRST so
            # the flow below starts from the same pristine state ──
            editor.setProperty("text", "   ")
            app.processEvents()
            out["whitespace_generate_enabled"] = generate.property("enabled")
            out["blank_action_hint"] = find("createActionHint").property("text")

            editor.setProperty("text", "ok")
            app.processEvents()
            out["filled_generate_enabled"] = generate.property("enabled")
            out["filled_action_hint"] = find("createActionHint").property("text")

            controller.busy = True
            app.processEvents()
            out["busy_generate_visible"] = generate.property("visible")
            out["busy_cancel_visible"] = cancel_btn.property("visible")

            controller.busy = False
            app.processEvents()
            out["idle_export_enabled"] = find("exportButton").property("enabled")
            out["idle_quick_enabled"] = find("quickExportButton").property("enabled")
            out["idle_play_enabled"] = play.property("enabled")

            editor.setProperty("text", "")
            app.processEvents()

            out["initial_generate_enabled"] = generate.property("enabled")
            editor.setProperty("text", "Xin chào thế giới")
            app.processEvents()
            out["filled_generate_enabled"] = generate.property("enabled")

            def metrics_text() -> str:
                return find("textMetricsLabel").property("text")

            # Script-aware metric chip (bead m9mr): a no-space CJK paragraph
            # must count its characters, not collapse to one whitespace
            # "word" (23 Han chars -> ~6s at 240 chars/min, 28 chars total).
            # Typed as a burst: the chip is debounced, so no metric pass runs
            # per keystroke — exactly one runs once typing pauses. Each step
            # waits on the chip text itself instead of sleeping past the
            # 250 ms debounce (a fixed sleep can miss it on a loaded worker).
            assert wait_for(lambda: metrics_text() == "4 từ · 17 ký tự · ~2s", 5000)
            controller.metrics_calls.clear()
            cjk = "你好。世界。今天天气很好。我们一起去公园散步吧。谢谢你。"
            for end in range(1, len(cjk) + 1):
                editor.setProperty("text", cjk[:end])
                app.processEvents()
            out["metrics_calls_during_burst"] = len(controller.metrics_calls)
            assert wait_for(lambda: metrics_text() == "23 từ · 28 ký tự · ~6s", 5000)
            out["metrics_calls_after_burst"] = list(controller.metrics_calls)
            out["cjk_metrics_text"] = metrics_text()
            editor.setProperty("text", "Xin chào thế giới")
            assert wait_for(lambda: metrics_text() == "4 từ · 17 ký tự · ~2s", 5000)
            out["vi_metrics_text"] = metrics_text()

            generate.click()
            app.processEvents()
            # Snapshot: the merged paragraph flow below appends to the live fake
            # list, which would otherwise leak into this tab's record.
            out["generate_calls"] = list(controller.generate_calls)
            out["slot_hits"] = list(controller.slot_hits)

            controller.busy = True
            app.processEvents()
            out["busy_generate_visible"] = generate.property("visible")
            out["busy_generate_busy"] = generate.property("busy")
            out["busy_cancel_visible"] = cancel_btn.property("visible")
            out["busy_cancel_text"] = cancel_btn.property("text")
            out["busy_label_visible"] = find("busyLabel").property("visible")
            out["busy_progress_visible"] = progress.property("visible")
            out["busy_progress_value"] = progress.property("value")
            out["busy_progress_indeterminate"] = progress.property("indeterminate")
            out["busy_play_enabled"] = play.property("enabled")

            cancel_btn.click()
            app.processEvents()
            out["cancel_calls"] = controller.cancel_calls

            controller.progress = 0.5
            app.processEvents()
            out["progress_mid"] = progress.property("value")
            out["indeterminate_mid"] = progress.property("indeterminate")

            controller.progress = 1.0
            app.processEvents()
            out["progress_full"] = progress.property("value")

            controller.hasAudio = True
            controller.lastExportPath = str(tmp / "generated.wav")
            controller.busy = True
            app.processEvents()
            out["play_enabled_while_busy_with_artifact"] = play.property("enabled")
            out["export_enabled_while_busy_with_artifact"] = find(
                "exportButton"
            ).property("enabled")
            out["quick_enabled_while_busy_with_artifact"] = find(
                "quickExportButton"
            ).property("enabled")
            controller.busy = False
            app.processEvents()
            out["play_enabled_after"] = play.property("enabled")
            out["progress_hidden_after"] = not progress.property("visible")
            out["cancel_hidden_after"] = not cancel_btn.property("visible")
            out["generate_visible_after"] = generate.property("visible")

            # ── merged para_generate (+para_cancel): the paragraph tab drives
            # its OWN facade over the same controller. pfind-scoped reads keep
            # the shared objectNames (generateButton/progressBar/…) unambiguous.
            # ──
            bridge.setCreateMode("document")
            bridge.setCurrentTab("create")
            app.processEvents()
            p_editor = pfind("paragraphEditor")
            p_generate = pfind("generateButton")
            p_progress = pfind("progressBar")
            p_cancel = pfind("cancelButton")
            p_play = pfind("playButton")
            para_long_text = "Đoạn thứ nhất.\\n\\nĐoạn thứ hai."

            out["para"] = {}
            out["para"]["cancel_hidden_idle"] = not p_cancel.property("visible")
            out["para"]["initial_generate_enabled"] = p_generate.property("enabled")
            p_editor.setProperty("text", para_long_text)
            app.processEvents()
            out["para"]["filled_generate_enabled"] = p_generate.property("enabled")

            p_generate.click()
            app.processEvents()
            # The text-tab flow already recorded its own call: keep only this one.
            out["para"]["generate_calls"] = controller.generate_calls[-1:]
            out["para"]["slot_hits"] = controller.slot_hits[-1:]
            out["para"]["char_count_text"] = pfind("charCountLabel").property("text")

            # ── Task 2.2 TransportDock (the bar is now a thin wrapper) ──
            from PySide6.QtCore import QPoint
            from PySide6.QtGui import QAccessible
            from PySide6.QtTest import QTest

            dock = {}
            # Voice chip: the shared VoicePicker in its compact skin, showing
            # the current voice; a REAL click opens the catalog popup.
            chip = paragraph_tab.findChildren(QQuickItem, "voicePicker")[0]
            dock["chip_compact"] = chip.property("compact")
            dock["chip_height"] = chip.height()
            dock["chip_label"] = chip.findChildren(
                QObject, "voicePickerTriggerLabel")[0].property("text")
            dock["chip_initials"] = chip.findChildren(
                QObject, "voiceChipInitials")[0].property("text")
            dock["chip_accessible"] = QAccessible.queryAccessibleInterface(
                chip).text(QAccessible.Text.Name)
            # The fake controller has no model, so the first-run setup overlay
            # covers the window and would eat a real click: point the fake at
            # a repo for the click only.
            controller.modelRepo = "pnnbao-ump/VieNeu-TTS"
            window.requestActivate()
            app.processEvents()
            centre = chip.mapToScene(QPointF(chip.width() / 2, chip.height() / 2))
            QTest.mouseClick(window, Qt.MouseButton.LeftButton,
                             Qt.KeyboardModifier.NoModifier,
                             QPoint(int(centre.x()), int(centre.y())))
            app.processEvents()
            dock["chip_click_opens"] = chip.property("popupOpen")
            QMetaObject.invokeMethod(chip, "closePopup")
            controller.modelRepo = ""
            app.processEvents()
            dock["chip_closed"] = not chip.property("popupOpen")

            # Ctrl+Enter (window shortcut, scoped to the visible dock) submits
            # this tab's text; plain Enter in the editor still types a newline.
            QMetaObject.invokeMethod(p_editor, "forceActiveFocus")
            app.processEvents()
            calls_before = len(controller.generate_calls)
            QTest.keyClick(window, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
            app.processEvents()
            dock["ctrl_enter_calls"] = controller.generate_calls[calls_before:]
            QTest.keyClick(window, Qt.Key.Key_Enter, Qt.KeyboardModifier.ControlModifier)
            app.processEvents()
            dock["ctrl_keypad_enter_calls"] = len(controller.generate_calls) - calls_before
            text_before = str(p_editor.property("text"))
            QTest.keyClick(window, Qt.Key.Key_Return)
            app.processEvents()
            text_after = str(p_editor.property("text"))
            dock["enter_adds_newline"] = (
                len(text_after) == len(text_before) + 1
                and text_after.count("\\n") == text_before.count("\\n") + 1
            )
            dock["enter_generate_calls"] = len(controller.generate_calls) - calls_before
            p_editor.setProperty("text", para_long_text)
            app.processEvents()

            controller.progress = 0.0  # a fresh submit restarts the meter
            # The text flow above left an artifact behind; reset it so this
            # tab's busy affordances match the fresh-controller state.
            controller.hasAudio = False
            controller.busy = True
            app.processEvents()
            out["para"]["busy_generate_visible"] = p_generate.property("visible")
            out["para"]["busy_generate_busy"] = p_generate.property("busy")
            out["para"]["busy_cancel_visible"] = p_cancel.property("visible")
            out["para"]["cancel_enabled_busy"] = p_cancel.property("enabled")
            out["para"]["busy_label_visible"] = pfind("busyLabel").property("visible")
            out["para"]["busy_progress_visible"] = p_progress.property("visible")
            out["para"]["busy_progress_value"] = p_progress.property("value")
            out["para"]["busy_progress_indeterminate"] = p_progress.property("indeterminate")
            out["para"]["busy_play_enabled"] = p_play.property("enabled")
            out["para"]["busy_import_enabled"] = pfind("importButton").property("enabled")
            dock["busy_stop_text"] = p_cancel.property("text")
            dock["busy_stop_variant"] = p_cancel.property("variant")
            # Same slot: Stop sits where Generate was (no reflow).
            dock["stop_same_width"] = p_cancel.property("width") == p_generate.property(
                "width")
            dock["busy_play_exists"] = p_play is not None
            esc_before = controller.cancel_calls
            QTest.keyClick(window, Qt.Key.Key_Escape)
            app.processEvents()
            dock["esc_cancel_calls"] = controller.cancel_calls - esc_before

            cancel_before = controller.cancel_calls
            p_cancel.click()
            app.processEvents()
            out["para"]["cancel_calls"] = controller.cancel_calls - cancel_before

            controller.progress = 0.5
            app.processEvents()
            out["para"]["progress_mid"] = p_progress.property("value")
            out["para"]["indeterminate_mid"] = p_progress.property("indeterminate")

            controller.progress = 1.0
            app.processEvents()
            out["para"]["progress_full"] = p_progress.property("value")

            controller.hasAudio = True
            controller.lastExportPath = str(tmp / "para.wav")
            controller.busy = True
            app.processEvents()
            out["para"]["play_enabled_while_busy_with_artifact"] = p_play.property("enabled")
            out["para"]["export_enabled_while_busy_with_artifact"] = pfind(
                "exportButton"
            ).property("enabled")
            controller.busy = False
            app.processEvents()
            out["para"]["play_enabled_after"] = p_play.property("enabled")
            out["para"]["export_enabled_after"] = pfind("exportButton").property("enabled")
            out["para"]["progress_hidden_after"] = not p_progress.property("visible")
            out["para"]["cancel_hidden_after"] = not p_cancel.property("visible")
            out["para"]["generate_visible_after"] = p_generate.property("visible")

            # Export split: the main part exports NOW in the format setting.
            export_btn = pfind("exportButton")
            dock["export_text_wav"] = export_btn.property("text")
            click_item(export_btn)
            app.processEvents()
            dock["export_main_calls"] = list(controller.export_audio_calls)

            def overlay_items():
                # Popups live under the window overlay: walk the C++ root item
                # (window.property("contentItem") is the content area only).
                return item_walk(window.contentItem())

            menu_names = ("exportFormatWav", "exportFormatMp3",
                          "quickExportButton", "saveAsButton")
            dock["menu_items_closed_resolve"] = all(
                bool(paragraph_tab.findChildren(QObject, n)) for n in menu_names)
            click_item(pfind("exportMenuButton"))
            app.processEvents()
            export_menu = pfind("exportMenu")
            dock["export_menu_open"] = export_menu.property("visible")
            open_items = {i.objectName(): i for i in overlay_items()
                          if i.objectName() in menu_names and i.isVisible()}
            dock["menu_texts"] = [
                str(open_items[n].property("text")) if n in open_items else None
                for n in menu_names
            ]
            dock["menu_min_height"] = min(
                (i.height() for i in open_items.values()), default=0)
            dock["wav_marked"] = pfind("exportFormatWav").property("marked")
            click_item(pfind("exportFormatMp3"))
            app.processEvents()
            dock["menu_closed_after_pick"] = not export_menu.property("visible")
            dock["format_after_mp3"] = controller.exportFormat
            dock["export_text_mp3"] = export_btn.property("text")
            dock["mp3_marked"] = pfind("exportFormatMp3").property("marked")
            click_item(pfind("quickExportButton"))
            app.processEvents()
            dock["quick_save_calls"] = controller.export_audio_calls[1:]
            controller.exportFormat = "wav"
            app.processEvents()

            dock["studio_text"] = pfind("studioButton").property("text")
            dock["studio_variant"] = pfind("studioButton").property("variant")

            # Live playback: ONE global setting, in the Create inspector
            # (FR-2.5 Phase 3 — it left the dock's former overflow menu).
            live = pfind("livePreviewToggle")
            dock["live_in_inspector"] = live in pfind("createInspector").findChildren(
                QObject, "livePreviewToggle")
            dock["live_in_dock"] = len(
                pfind("createDock").findChildren(QObject, "livePreviewToggle"))
            dock["overflow_gone"] = not paragraph_tab.findChildren(
                QObject, "dockOverflowButton")
            dock["live_text"] = live.property("text")
            dock["live_checked_initial"] = live.property("checked")
            controller.livePreview = True
            app.processEvents()
            dock["live_follows_controller"] = live.property("checked")
            click_item(live)
            app.processEvents()
            dock["live_write_back"] = controller.livePreview
            dock["live_checked_after_click"] = live.property("checked")
            controller.livePreview = False
            app.processEvents()
            out["para"]["dock"] = dock

            # ── Create inspector (FR-3.3 / AC-6), document mode ──
            insp = {}
            inspector = paragraph_tab.findChildren(QQuickItem, "createInspector")[0]

            def insp_items(root_item, name):
                # Repeater delegates are visual-tree only (see item_walk);
                # top-to-bottom order.
                found = [i for i in item_walk(root_item) if i.objectName() == name]
                return sorted(found, key=lambda i: i.mapToScene(QPointF(0, 0)).y())

            def insp_text(name):
                return pfind(name).property("text")

            insp["chip_voice"] = chip.property("effectiveVoice")
            insp["name"] = insp_text("inspectorVoiceName")
            insp["persona"] = insp_text("inspectorVoicePersona")
            click_item(pfind("inspectorAuditionButton"))
            app.processEvents()
            insp["audition_calls"] = controller.audition_calls[-1:]
            insp["audition_text_while_playing"] = insp_text("inspectorAuditionButton")
            controller.stopAudition()
            app.processEvents()

            insp["empty_visible_before"] = bool(pfind("inspectorRecentEmpty").property("visible"))
            controller.recentVoices = [
                {"id": "eva_north", "label": "Eva — Nữ · Bắc · Dịu dàng", "name": "Eva",
                 "gender": "Nữ", "region": "Bắc", "style": "Dịu dàng", "cloned": False},
                {"id": "my_clone", "label": "my_clone", "name": "my_clone",
                 "gender": "", "region": "", "style": "", "cloned": True},
                {"id": DEFAULT_VOICE, "label": "Adam — Nam · Bắc · Ấm áp", "name": "Adam",
                 "gender": "Nam", "region": "Bắc", "style": "Ấm áp", "cloned": False},
            ]
            app.processEvents()
            window.grabWindow()
            app.processEvents()
            rows = insp_items(inspector, "inspectorRecentRow")
            insp["empty_visible_after"] = bool(pfind("inspectorRecentEmpty").property("visible"))
            insp["recent_names"] = [
                insp_items(r, "inspectorRecentName")[0].property("text") for r in rows]
            insp["recent_personas"] = [
                [p.property("text") for p in insp_items(r, "inspectorRecentPersona")
                 if p.isVisible()] for r in rows]
            insp["recent_heights"] = [round(r.height()) for r in rows]
            auditions = [insp_items(r, "inspectorRecentAudition")[0] for r in rows]
            insp["recent_audition_labels"] = [a.property("accessibleLabel") for a in auditions]
            insp["recent_audition_sizes"] = [
                [round(a.width()), round(a.height())] for a in auditions]
            # Selecting a recent row moves the ONE selection (the dock chip)
            # and the card follows it.
            click_item(rows[0])
            app.processEvents()
            insp["after_select_chip"] = chip.property("selectedVoice")
            insp["after_select_name"] = insp_text("inspectorVoiceName")
            insp["after_select_persona"] = insp_text("inspectorVoicePersona")
            insp["after_select_chip_label"] = chip.findChildren(
                QObject, "voicePickerTriggerLabel")[0].property("text")
            # A clone carries no persona fields: the line hides, no stray "·".
            click_item(rows[1])
            app.processEvents()
            insp["clone_name"] = insp_text("inspectorVoiceName")
            insp["clone_persona_visible"] = bool(
                pfind("inspectorVoicePersona").property("visible"))
            click_item(auditions[2])
            app.processEvents()
            insp["row_audition_calls"] = controller.audition_calls[-1:]
            controller.stopAudition()
            # "Đổi giọng…" opens the Giọng đọc library (Task 3.5): voice
            # browsing lives on its own destination, not in the dock popup.
            # A clone view left open earlier is not where it lands.
            bridge.setVoicesView("clone")
            click_item(pfind("inspectorChangeVoiceButton"))
            app.processEvents()
            insp["change_opens"] = [
                bridge.currentTab, bridge.voicesView, bool(chip.property("popupOpen"))
            ]
            bridge.setCurrentTab("create")
            app.processEvents()
            QMetaObject.invokeMethod(chip, "selectVoice", Q_ARG("QVariant", DEFAULT_VOICE))
            app.processEvents()

            # Sliders write the EXISTING settings (a press lands mid-track:
            # 0.5..2.0 → 1.25, 0.0..2.0 → 1.0). The fake has no model, so the
            # setup overlay would eat real clicks: point it at a repo first.
            controller.modelRepo = "pnnbao-ump/VieNeu-TTS"
            controller.recentVoices = []
            window.requestActivate()
            app.processEvents()
            window.grabWindow()
            app.processEvents()
            # The beside column scrolls on its own when the window is too
            # short for it: bring its bottom (the sliders) into view.
            side = pfind("createInspectorSlot")
            side.setProperty("contentY", max(
                0.0, float(side.property("contentHeight")) - float(side.property("height"))))
            window.grabWindow()
            app.processEvents()
            for name in ("inspectorSpeedSlider", "inspectorPauseSlider"):
                # Past the double-click interval: two quick presses would
                # arrive as a double click.
                wait_ms(app.styleHints().mouseDoubleClickInterval() + 100)
                slider = paragraph_tab.findChildren(QQuickItem, name)[0]
                centre = slider.mapToScene(QPointF(slider.width() / 2, slider.height() / 2))
                QTest.mouseClick(window, Qt.MouseButton.LeftButton,
                                 Qt.KeyboardModifier.NoModifier,
                                 QPoint(int(centre.x()), int(centre.y())))
                app.processEvents()
            insp["speed_written"] = controller.speed
            insp["pause_written"] = controller.silenceP
            insp["speed_value_text"] = insp_text("inspectorSpeedValue")
            insp["pause_value_text"] = insp_text("inspectorPauseValue")
            # Task 6.1 slider debounce: dragging while pressed=True must not
            # spam controller writes; release commits once, and non-drag moved
            # events debounce through the 200 ms Timer.
            speed_slider = paragraph_tab.findChildren(QQuickItem, "inspectorSpeedSlider")[0]
            pause_slider = paragraph_tab.findChildren(QQuickItem, "inspectorPauseSlider")[0]
            controller.speed_writes.clear()
            speed_slider.setProperty("pressed", True)
            for val in (1.4, 1.6, 1.8):
                speed_slider.setProperty("value", val)
                speed_slider.moved.emit()
                app.processEvents()
            insp["speed_writes_during_drag"] = list(controller.speed_writes)
            speed_slider.setProperty("pressed", False)
            app.processEvents()
            insp["speed_writes_after_release"] = list(controller.speed_writes)
            controller.speed_writes.clear()
            speed_slider.setProperty("value", 1.35)
            speed_slider.moved.emit()
            app.processEvents()
            insp["speed_writes_before_debounce"] = list(controller.speed_writes)
            wait_for(lambda: len(controller.speed_writes) >= 1, 1500)
            insp["speed_writes_after_debounce"] = list(controller.speed_writes)

            controller.silence_p_writes.clear()
            pause_slider.setProperty("pressed", True)
            for val in (0.4, 0.8, 1.25):
                pause_slider.setProperty("value", val)
                pause_slider.moved.emit()
                app.processEvents()
            insp["pause_writes_during_drag"] = list(controller.silence_p_writes)
            pause_slider.setProperty("pressed", False)
            app.processEvents()
            insp["pause_writes_after_release"] = list(controller.silence_p_writes)
            controller.silence_p_writes.clear()
            pause_slider.setProperty("value", 0.65)
            pause_slider.moved.emit()
            app.processEvents()
            insp["pause_writes_before_debounce"] = list(controller.silence_p_writes)
            wait_for(lambda: len(controller.silence_p_writes) >= 1, 1500)
            insp["pause_writes_after_debounce"] = list(controller.silence_p_writes)
            # …and the binding follows a write made elsewhere (Settings).
            controller.speed = 1.0
            controller.silenceP = 0.15
            app.processEvents()
            insp["speed_follows"] = pfind("inspectorSpeedSlider").property("value")
            insp["pause_follows"] = pfind("inspectorPauseSlider").property("value")
            controller.modelRepo = ""
            side.setProperty("contentY", 0.0)
            app.processEvents()

            # Responsive: a right column from a 1000 px window, stacked under
            # the editor below it.
            doc_card = paragraph_tab.findChildren(QQuickItem, "documentEditorCard")[0]

            def scene_rect(item):
                p = item.mapToScene(QPointF(0, 0))
                return [round(p.x()), round(p.y()),
                        round(p.x() + item.width()), round(p.y() + item.height())]

            default_width = window.width()
            window.grabWindow()
            app.processEvents()
            insp["wide_window"] = window.width()
            insp["wide_editor"] = scene_rect(doc_card)
            insp["wide_inspector"] = scene_rect(inspector)
            window.setWidth(900)
            window.grabWindow()
            app.processEvents()
            insp["narrow_editor"] = scene_rect(doc_card)
            insp["narrow_inspector"] = scene_rect(inspector)
            insp["narrow_beside_slot_visible"] = bool(
                pfind("createInspectorSlot").property("visible"))
            window.setWidth(default_width)
            window.grabWindow()
            app.processEvents()
            out["para"]["inspector"] = insp
        elif scenario == "para_import_guard":
            # Missing-slot guard: a controller WITHOUT importDocument must never
            # crash the tab — the error label explains instead.
            bridge.setCreateMode("document")
            bridge.setCurrentTab("create")
            app.processEvents()
            out["invoked"] = QMetaObject.invokeMethod(
                paragraph_tab, "importPath", Q_ARG("QVariant", str(tmp / "missing.txt"))
            )
            app.processEvents()
            err = pfind("errorLabel")
            out["error_visible"] = err.property("visible")
            out["error_text"] = err.property("text")
            out["editor_unchanged"] = pfind("paragraphEditor").property("text") == ""
            out["no_import_recorded"] = getattr(controller, "import_calls", []) == []
        elif scenario == "para_group":
            bridge.setCreateMode("document")
            bridge.setCurrentTab("create")
            app.processEvents()

            # The queue is the tab's "Tệp" mode (full redesign): the editor and
            # the queue are mutually exclusive surfaces under one mode switch,
            # so switch modes through the tab's own entry point first.
            out["mode_initial"] = paragraph_tab.property("mode")
            out["editor_card_visible_in_text"] = bool(
                pfind("documentEditorCard").property("visible")
            )
            out["card_hidden_in_text"] = not pfind("batchQueueCard").property("visible")

            # Layout stability: the page header and the mode switch must hold
            # the same scene coordinates in every mode — a stale scroll offset
            # or the scrollbar gutter appearing/disappearing must not shift
            # them. pfind's QObject wrappers expose no mapToScene, so the
            # items are looked up typed as QQuickItem. Since FR-3.2 both sit
            # in the create page's pinned header above the scrolling
            # workspace.
            header_item = paragraph_tab.findChildren(QQuickItem, "createHeader")[0]
            tabs_item = paragraph_tab.findChildren(QQuickItem, "createModeSwitch")[0]

            def scene_pos(item):
                p = item.mapToScene(QPointF(0, 0))
                return [round(p.x()), round(p.y())]

            def top_positions():
                return {
                    "header": scene_pos(header_item),
                    "tabs": scene_pos(tabs_item),
                }

            def pump():
                app.processEvents()
                window.grabWindow()
                app.processEvents()

            pump()
            out["pos_text"] = top_positions()
            QMetaObject.invokeMethod(paragraph_tab, "setMode", Q_ARG("QVariant", "files"))
            pump()
            out["mode_after_switch"] = paragraph_tab.property("mode")
            out["editor_card_hidden_in_files"] = not pfind(
                "documentEditorCard"
            ).property("visible")
            out["pos_files"] = top_positions()
            QMetaObject.invokeMethod(
                paragraph_tab, "setMode", Q_ARG("QVariant", "compose"))
            pump()
            out["pos_srt"] = top_positions()
            QMetaObject.invokeMethod(
                paragraph_tab, "setMode", Q_ARG("QVariant", "document"))
            pump()
            out["pos_text_again"] = top_positions()

            # A stale scroll offset pending at the switch must be dropped:
            # at a short window height text mode scrolls for real, and
            # switching to files must land the header/tabs back on the
            # short-height baseline (the tab stays in "files" for the queue
            # flow below).
            default_window_height = window.height()
            window.setHeight(520)
            pump()
            out["pos_short_text"] = top_positions()
            page_flick = pfind("pageScrollView").property("contentItem")
            max_scroll = (float(page_flick.property("contentHeight"))
                          - float(page_flick.property("height")))
            out["page_max_scroll"] = max_scroll
            page_flick.setProperty("contentY", min(120.0, max_scroll))
            pump()
            out["pos_stale"] = top_positions()
            out["content_y_stale"] = float(page_flick.property("contentY"))
            QMetaObject.invokeMethod(paragraph_tab, "setMode", Q_ARG("QVariant", "files"))
            pump()
            out["pos_after_stale"] = top_positions()
            out["content_y_after_switch"] = float(page_flick.property("contentY"))
            window.setHeight(default_window_height)
            pump()
            out["pos_files_restored"] = top_positions()

            card = pfind("batchQueueCard")
            out["card_visible"] = bool(card.property("visible"))
            dialog = pfind("batchImportDialog")
            # fileMode (QQuickFileDialog::FileMode) has no PySide6 property
            # converter (same caveat as importDialog): reading it RAISES, so
            # record None on failure; the multi-select contract is pinned by
            # the QML source and by the addFiles routing below.
            try:
                out["dialog_file_mode"] = dialog.property("fileMode")
            except RuntimeError:
                out["dialog_file_mode"] = None
            out["empty_list_hidden"] = not pfind("batchFileList").property("visible")
            out["empty_hint_visible"] = bool(
                pfind("batchEmptyHint").property("visible")
            )
            out["run_all_disabled_empty"] = not pfind("runAllButton").property("enabled")

            fake_batch.items = [
                {"uid": 1, "sourcePath": "/tmp/a.txt", "fileName": "a.txt",
                 "status": "pending", "error": "", "wavPath": "", "progress": 0.0},
                {"uid": 2, "sourcePath": "/tmp/b.txt", "fileName": "b.txt",
                 "status": "ready", "error": "", "wavPath": "/tmp/out/b.wav",
                 "progress": 1.0},
            ]
            out["list_visible_populated"] = wait_for(
                lambda: pfind("batchFileList").property("visible") is True
            )
            pump()
            out["pos_files_populated"] = top_positions()
            out["run_all_enabled_populated"] = pfind("runAllButton").property("enabled")
            out["summary_text"] = pfind("batchRunSummary").property("text")

            # Row-level model (perf 6.4): a progress/status update on one row
            # keeps every delegate alive instead of rebuilding the list.
            from shiboken6 import Shiboken

            def batch_rows():
                return {Shiboken.getCppPointer(r)[0] for r in ifind("batchFileRow")}

            rows_before = batch_rows()
            fake_batch.items = [
                {**fake_batch.items[0], "status": "rendering", "progress": 0.4},
                fake_batch.items[1],
            ]
            pump()
            out["batch_rows_before"] = len(rows_before)
            out["batch_rows_survive_update"] = batch_rows() == rows_before
            out["batch_row0_status"] = (
                fake_batch.itemModel.get(0).get("status")
            )
            fake_batch.items = [
                {**fake_batch.items[0], "status": "pending", "progress": 0.0},
                fake_batch.items[1],
            ]
            pump()

            click_item(pfind("runAllButton"))
            out["run_all_calls"] = fake_batch.ran
            click_item(pfind("addFilesButton"))  # opens the file dialog (offscreen)
            click_item(pfind("clearFinishedButton"))

            # Regression pin (bead qef): onAccepted converts via root.toLocalPath,
            # so the helper MUST live on the card (it originally sat on the
            # FileDialog → TypeError natively, selections silently dropped).
            # The offscreen fallback rejects selectedFiles writes, so the full
            # accept path is pinned in two parts: the card-level conversion,
            # and accept() reaching the controller at all.
            one = tmp / "one.txt"
            one.write_text("nội dung một", encoding="utf-8")
            local = QMetaObject.invokeMethod(
                card, "toLocalPath", Q_RETURN_ARG("QVariant"),
                Q_ARG("QVariant", QUrl.fromLocalFile(str(one))),
            )
            out["card_tolocalpath_matches"] = Path(str(local)) == one
            calls_before = len(fake_batch.added)
            QMetaObject.invokeMethod(pfind("batchImportDialog"), "accept")
            app.processEvents()
            out["dialog_accept_reached_controller"] = (
                len(fake_batch.added) == calls_before + 1
            )

            # Drop routing: several urls → the batch queue; one url → editor.
            one = tmp / "one.txt"
            two = tmp / "two.txt"
            one.write_text("nội dung một", encoding="utf-8")
            two.write_text("nội dung hai", encoding="utf-8")
            out["multi_drop_invoked"] = QMetaObject.invokeMethod(
                paragraph_tab, "handleDroppedUrls",
                Q_ARG("QVariant", [QUrl.fromLocalFile(str(one)), QUrl.fromLocalFile(str(two))]),
            )
            out["multi_drop_added"] = list(fake_batch.added)
            single = tmp / "single.txt"
            single.write_text("nội dung đơn", encoding="utf-8")
            out["single_drop_invoked"] = QMetaObject.invokeMethod(
                paragraph_tab, "handleDroppedUrls",
                Q_ARG("QVariant", [QUrl.fromLocalFile(str(single))]),
            )
            app.processEvents()
            # The fake controller's import seam emits its pinned text; the
            # editor receiving ANY imported text proves the single-file route.
            out["editor_after_single_drop"] = pfind("paragraphEditor").property("text")
            out["editor_changed_by_single_drop"] = (
                pfind("paragraphEditor").property("text") == "Xin chào\\nThế giới"
            )

            results["para_batch"] = out
            out = {"scenario": "srt_surface"}
            # The `subtitleController` context property must beat AppCard's own
            # `subtitle` header string: loaded/cues only resolve through it.
            bridge.setCurrentTab("subtitles")
            app.processEvents()
            card = sfind("subtitleCard")
            out["card_available"] = card.property("available")
            cue_list = sfind("subtitleCueList")
            out["card_loaded"] = card.property("loaded")
            out["cue_list_visible"] = bool(cue_list.property("visible"))
            out["cue_model_count"] = cue_list.property("count")
            out["empty_hint_hidden"] = not sfind("subtitleEmptyHint").property("visible")

            # Follow-scroll: activating a far cue scrolls the list to it, and
            # exactly one delegate binds `active` from subtitleController.
            out["initial_content_y"] = cue_list.property("contentY")
            fake_subtitle.activeCue = 40
            app.processEvents()
            out["follow_scroll_content_y"] = cue_list.property("contentY")
            rows = ifind("subtitleCueRow")
            out["active_rows"] = sum(1 for r in rows if r.property("active"))

            # Rate slider (perf_hardening FR-2.6): a real mouse drag across
            # many 0.05 steps writes rateCap ONCE, on release; keyboard steps
            # are debounced into one write as well.
            import time as _time

            from PySide6.QtGui import QKeyEvent

            slider = sfind("subtitleRateSlider")
            window = slider.window()

            def slider_point(fraction):
                x = slider.property("leftPadding") + fraction * slider.property("availableWidth")
                return slider.mapToScene(QPointF(x, slider.height() / 2))

            def mouse(evt_type, point, buttons):
                ev = QMouseEvent(
                    evt_type, point, point, point,
                    Qt.MouseButton.LeftButton, buttons,
                    Qt.KeyboardModifier.NoModifier,
                )
                QCoreApplication.sendEvent(window, ev)
                app.processEvents()

            def pump(seconds):
                deadline = _time.monotonic() + seconds
                while _time.monotonic() < deadline:
                    app.processEvents()
                    _time.sleep(0.01)

            # Real pointer input: lift the first-run model overlay (its scrim
            # swallows every click while no model source is configured).
            controller.modelRepo = "smoke/model"
            app.processEvents()
            fake_subtitle.rate_cap_sets.clear()
            held = Qt.MouseButton.LeftButton
            mouse(QEvent.MouseButtonPress, slider_point(0.5), held)
            for step in range(1, 11):
                mouse(QEvent.MouseMove, slider_point(0.5 + step * 0.04), held)
            out["rate_sets_while_dragging"] = list(fake_subtitle.rate_cap_sets)
            out["rate_slider_pressed"] = bool(slider.property("pressed"))
            mouse(QEvent.MouseButtonRelease, slider_point(0.9), Qt.MouseButton.NoButton)
            out["rate_sets_after_release"] = list(fake_subtitle.rate_cap_sets)
            out["rate_cap_after_release"] = round(fake_subtitle.rateCap, 2)

            fake_subtitle.rate_cap_sets.clear()
            slider.forceActiveFocus()
            for _ in range(3):
                for evt_type in (QEvent.KeyPress, QEvent.KeyRelease):
                    QCoreApplication.sendEvent(
                        slider,
                        QKeyEvent(evt_type, Qt.Key.Key_Left, Qt.KeyboardModifier.NoModifier),
                    )
                app.processEvents()
            out["rate_sets_during_keys"] = list(fake_subtitle.rate_cap_sets)
            pump(0.6)
            out["rate_sets_after_keys"] = list(fake_subtitle.rate_cap_sets)
            controller.modelRepo = ""
            app.processEvents()

            # Export-state polish: the SRT export button needs a rendered
            # track, and exporting disables every mutating control.
            export_srt_btn = sfind("subtitleExportSrtButton")
            out["srt_export_enabled_rendered"] = export_srt_btn.property("enabled")
            fake_subtitle.rendered = False
            app.processEvents()
            out["srt_export_disabled_unrendered"] = not export_srt_btn.property("enabled")
            # Before a track exists the play button advertises render-then-play.
            out["play_label_no_track"] = sfind("subtitlePlayButton").property("text")
            fake_subtitle.rendered = True
            app.processEvents()
            out["play_label_has_track"] = sfind("subtitlePlayButton").property("text")
            export_wav_btn = sfind("subtitleExportWavButton")
            out["export_label_wav"] = export_wav_btn.property("text")
            controller.exportFormat = "mp3"
            app.processEvents()
            out["export_label_mp3"] = export_wav_btn.property("text")
            controller.exportFormat = "wav"
            app.processEvents()
            fake_subtitle.exporting = True
            app.processEvents()
            out["exporting_disables_controls"] = not any(
                bool(sfind(name).property("enabled"))
                for name in (
                    "subtitleImportButton",
                    "subtitleModeCombo",
                    "subtitleRateSlider",
                    "subtitleOffsetField",
                    "subtitleMergeToggle",
                    "subtitleVoicePicker",
                    "subtitleRenderButton",
                    "subtitlePlayButton",
                    "subtitleExportWavButton",
                    "subtitleExportSrtButton",
                )
            )
            fake_subtitle.exporting = False
            app.processEvents()

            # Escape routes to cancelRender while SRT renders, and still to
            # controller.cancel for a regular busy job.
            escape_found = subtitles_tab().findChildren(
                QObject, "paragraphEscapeShortcut"
            )
            out["escape_found"] = bool(escape_found)
            if escape_found:
                escape = escape_found[0]
                out["escape_disabled_idle"] = not escape.property("enabled")
                fake_subtitle.rendering = True
                app.processEvents()
                out["escape_enabled_srt_rendering"] = escape.property("enabled")
                escape.activated.emit()
                app.processEvents()
                out["srt_cancel_render_calls"] = fake_subtitle.cancel_render_calls
                out["controller_cancel_calls"] = controller.cancel_calls
                fake_subtitle.rendering = False
                controller.busy = True
                app.processEvents()
                out["escape_enabled_busy"] = escape.property("enabled")
                escape.activated.emit()
                app.processEvents()
                out["controller_cancel_calls_after"] = controller.cancel_calls

            # ── profile-scoped voice catalog on THIS surface: the SRT picker
            # binds `enabled` at the instance (available/busy/exporting), which
            # REPLACES the component's own gate — the capability fact must be
            # re-read, or a profile with nothing to offer reads as usable. ──
            controller.busy = False
            app.processEvents()
            srt_picker = sfind("subtitleVoicePicker")
            render_button = sfind("subtitleRenderButton")
            out["vieneu_picker_enabled"] = bool(srt_picker.property("enabled"))
            out["vieneu_picker_ids"] = [
                row["id"] for row in qjs_to_py(srt_picker.property("flatModel"))
            ]

            # Qwen Base before its first enrollment: nothing to pick.
            controller._engine_profile = "qwen_base_0_6b"
            controller._engine_profile_label = "Qwen3-TTS Base 0.6B"
            controller._profile_voices = []
            controller._profile_clones = []
            controller.engineProfileChanged.emit()
            controller.engineProfilesChanged.emit()
            controller.profileCatalogChanged.emit()
            app.processEvents()
            out["base_empty_picker"] = {
                "enabled": bool(srt_picker.property("enabled")),
                "reason": str(srt_picker.property("unavailableReason")),
                "render_enabled": bool(render_button.property("enabled")),
                "render_reason": str(render_button.property("disabledReason")),
            }

            # With an enrolled clone the picker comes back on, offering exactly
            # that clone (never another engine's voice).
            controller._profile_clones = [
                {"id": "clone_1", "label": "Giọng của tôi", "transcript": "xin chào"}
            ]
            controller.profileCatalogChanged.emit()
            app.processEvents()
            out["base_clone_picker"] = {
                "enabled": bool(srt_picker.property("enabled")),
                "flat_ids": [
                    row["id"] for row in qjs_to_py(srt_picker.property("flatModel"))
                ],
            }
            QMetaObject.invokeMethod(srt_picker, "openPopup")
            app.processEvents()
            srt_lists = srt_picker.findChildren(QObject, "voicePickerList")
            popup_item = srt_lists[0].parentItem().parentItem() if srt_lists else None
            popup_top_left = (
                popup_item.mapToScene(QPointF(0, 0)) if popup_item is not None else QPointF(-1, -1)
            )
            QMetaObject.invokeMethod(srt_picker, "closePopup")
            app.processEvents()
            popup_within_window = bool(
                popup_item is not None
                and popup_top_left.x() >= 0
                and popup_top_left.x() + popup_item.width() <= window.width()
                and popup_top_left.y() >= 0
                and popup_top_left.y() + popup_item.height() <= window.height()
            )
            popup_item = None
            # FR-2.3: three segmented stages; impossible stages are disabled
            # with a reason, the cue list stays visible in Prepare/Produce, and
            # a programmatic load auto-selects the stage.
            stage_switch = sfind("subtitleStageSwitch")
            out["stage_values"] = [
                row["value"] for row in qjs_to_py(stage_switch.property("model"))
            ]
            out["stage_default"] = str(stage_switch.property("currentValue"))
            QMetaObject.invokeMethod(stage_switch, "activated", Q_ARG(str, "prepare"))
            app.processEvents()
            out["stage_prepare"] = str(stage_switch.property("currentValue"))
            out["cue_list_visible_prepare"] = bool(
                sfind("subtitleCueList").property("visible")
            )
            out["ai_bar_visible_prepare"] = bool(
                sfind("subtitleAiBar").property("visible")
            )
            out["timing_panel_visible_prepare"] = bool(
                sfind("subtitleTimingPanel").property("visible")
            )
            QMetaObject.invokeMethod(stage_switch, "activated", Q_ARG(str, "produce"))
            app.processEvents()
            out["stage_produce"] = str(stage_switch.property("currentValue"))
            out["cue_list_visible_produce"] = bool(
                sfind("subtitleCueList").property("visible")
            )
            out["timing_panel_visible_produce"] = bool(
                sfind("subtitleTimingPanel").property("visible")
            )
            # Task 5.1: the extraction into Subtitle* components must not drop
            # or rename a single objectName (NFR-1); collect from the tab root,
            # including Repeater delegates that findChildren cannot reach.
            _tab_names = {o.objectName() for o in subtitles_tab().findChildren(QObject)}
            _tab_names.update(i.objectName() for i in item_walk(subtitles_tab()))
            out["subtitle_names"] = sorted(name for name in _tab_names if name)
            fake_subtitle.loaded = False
            app.processEvents()
            out["stage_disabled_when_empty"] = [
                bool(row["enabled"]) for row in qjs_to_py(stage_switch.property("model"))
            ]
            out["stage_reasons_when_empty"] = [
                str(row.get("reason", ""))
                for row in qjs_to_py(stage_switch.property("model"))
            ]
            QMetaObject.invokeMethod(stage_switch, "activated", Q_ARG(str, "prepare"))
            app.processEvents()
            out["stage_blocked_when_empty"] = str(stage_switch.property("currentValue"))
            fake_subtitle.loaded = True
            app.processEvents()
            QMetaObject.invokeMethod(stage_switch, "activated", Q_ARG(str, "prepare"))
            app.processEvents()

            # FR-2.4: two-choice launcher + one drop seam that routes .srt to
            # importSrt and anything else to importVideo.
            fake_subtitle.loaded = False
            app.processEvents()
            out["launcher_visible"] = bool(
                sfind("subtitleEmptyLauncher").property("visible")
            )
            out["launcher_cards_clickable"] = [
                bool(sfind(name).property("clickable"))
                for name in ("subtitleEmptyVideoCard", "subtitleEmptySrtCard")
            ]
            out["drop_enabled_when_empty"] = bool(
                sfind("subtitleEmptyDropArea").property("enabled")
            )
            subtitle_card = sfind("subtitleCard")
            out["drop_accepted"] = [
                bool(
                    QMetaObject.invokeMethod(
                        subtitle_card,
                        "handleDroppedUrls",
                        Q_RETURN_ARG("QVariant"),
                        Q_ARG("QVariant", [QUrl.fromLocalFile("/tmp/demo.srt")]),
                    )
                ),
                bool(
                    QMetaObject.invokeMethod(
                        subtitle_card,
                        "handleDroppedUrls",
                        Q_RETURN_ARG("QVariant"),
                        Q_ARG("QVariant", [QUrl.fromLocalFile("/tmp/demo.mp4")]),
                    )
                ),
            ]
            out["dropped_imports"] = list(fake_subtitle.imported)
            fake_subtitle.loaded = True
            app.processEvents()
            QMetaObject.invokeMethod(stage_switch, "activated", Q_ARG(str, "prepare"))
            app.processEvents()
            out["launcher_hidden_when_loaded"] = not bool(
                sfind("subtitleEmptyLauncher").property("visible")
            )

            edit_btns = ifind("subtitleCueEditButton")
            cue_edit_icon = str(edit_btns[0].property("iconKind")) if edit_btns else ""
            speaker_bar_visible = bool(sfind("subtitleSpeakerBar").property("visible"))
            ai_bar_visible = bool(sfind("subtitleAiBar").property("visible"))

            # FR-3.1/3.2: ordered, labelled, explained AI actions; cancel is
            # present while idle; translation target travels to the slot.
            ai_names = (
                "subtitleRefineAsrButton",
                "subtitleTranslateDubButton",
                "subtitleFitTimingButton",
            )
            out["ai_group_label"] = str(sfind("subtitleAiGroupLabel").property("text"))
            out["ai_order"] = [
                name
                for name, _ in sorted(
                    ((name, sfind(name)) for name in ai_names),
                    key=lambda pair: pair[1].x(),
                )
            ]
            out["ai_tooltips"] = [
                str(sfind(name).property("tooltipText")) for name in ai_names
            ]
            cancel_ai = sfind("subtitleCancelAiButton")
            out["ai_cancel"] = {
                "visible": bool(cancel_ai.property("visible")),
                "enabled": bool(cancel_ai.property("enabled")),
                "reason": str(cancel_ai.property("disabledReason")),
            }
            # FR-3.3: one diarization affordance per stage.
            out["diarize_outside_ai_bar"] = not bool(
                sfind("subtitleAiBar").findChildren(QObject, "subtitleDiarizeButton")
            )
            out["diarize_in_speaker_bar"] = bool(
                sfind("subtitleSpeakerBar").findChildren(QObject, "subtitleDiarizeButton")
            )
            translate_combo = sfind("subtitleTranslateLanguageCombo")
            out["translate_options"] = [
                row["code"] for row in qjs_to_py(translate_combo.property("model"))
            ]
            translate_combo.setProperty("currentIndex", 2)
            QMetaObject.invokeMethod(translate_combo, "activated", Q_ARG(int, 2))
            app.processEvents()
            click_item(sfind("subtitleTranslateDubButton"))
            app.processEvents()
            out["translate_target_after_pick"] = str(
                sfind("subtitleCard").property("translateTargetLanguage")
            )
            out["ai_calls"] = list(fake_subtitle.ai_calls)
            # FR-7.2: Prepare-stage glossary editor binds to llmGlossary and
            # commits via setLlmGlossary.
            glossary_field = sfind("subtitleGlossaryField")
            out["glossary_initial"] = str(glossary_field.property("text"))
            glossary_field.setProperty("text", "An -> An; SPEAKER_01 -> SPEAKER_02: anh - em")
            QMetaObject.invokeMethod(glossary_field, "editingFinished")
            app.processEvents()
            out["glossary_calls"] = list(fake_subtitle.glossary_calls)
            # FR-3.4: per-speaker casting goes through the catalog picker.
            picker = ifind("subtitleSpeakerVoicePicker")[0]
            QMetaObject.invokeMethod(picker, "voiceActivated", Q_ARG(str, "voice_en_01"))
            app.processEvents()
            out["speaker_calls"] = list(fake_subtitle.speaker_calls)
            out["speaker_no_raw_field"] = not bool(ifind("subtitleSpeakerVoiceField"))
            out["panel_classes"] = {
                name: str(sfind(name).metaObject().className())
                for name in (
                    "subtitleVideoBar",
                    "subtitleVideoPreview",
                    "subtitleTimingPanel",
                    "subtitleSpeakerBar",
                )
            }
            out["progress_labels"] = {
                "dock": str(sfind("subtitleProgressBar").property("accessibleLabel")),
                "ai": str(sfind("subtitleAiProgressBar").property("accessibleLabel")),
            }
            # FR-3.5: a disabled gated control always explains itself.
            gated_names = (
                "subtitleImportButton",
                "subtitleImportVideoButton",
                "subtitleTranscribeButton",
                "subtitleDiarizeToggle",
                "subtitleEmbedSrtToggle",
                "subtitleEmbedModeCombo",
                "subtitleRefineAsrButton",
                "subtitleFitTimingButton",
                "subtitleTranslateDubButton",
                "subtitleCueEditButton",
                "subtitleModeCombo",
                "subtitleMergeToggle",
                "subtitleRateSlider",
                "subtitleMaxGapField",
                "subtitleOffsetField",
                "subtitleDiarizeButton",
                "subtitleSpeakerSampleButton",
                "subtitleUseCurrentVoiceForSpeakerButton",
                "subtitleCloneSpeakerButton",
            )
            fake_subtitle._ai_busy = True
            fake_subtitle.aiBusyChanged.emit()
            app.processEvents()
            def gated_item(name):
                found = ifind(name)
                return found[0] if found else sfind(name)

            out["busy_reasons"] = {
                name: str(gated_item(name).property("disabledReason")) for name in gated_names
            }
            fake_subtitle._ai_busy = False
            fake_subtitle.aiBusyChanged.emit()
            app.processEvents()

            # FR-3.6/3.7: non-fatal hint channel + dismissible, tone-aware banner.
            fake_subtitle._hint_text = "Chưa có bản âm thanh — hãy tạo trước."
            fake_subtitle.hintTextChanged.emit()
            app.processEvents()
            hint_label = sfind("subtitleHintLabel")
            out["hint"] = {
                "text": str(hint_label.property("text")),
                "visible": bool(hint_label.property("visible")),
            }
            fake_subtitle._hint_text = ""
            fake_subtitle.hintTextChanged.emit()
            app.processEvents()
            fake_subtitle._error_text = "Nhãn người nói được tạo bằng phương pháp dự phòng."
            fake_subtitle._notice_level = "warning"
            fake_subtitle.errorTextChanged.emit()
            fake_subtitle.noticeLevelChanged.emit()
            app.processEvents()
            banner = sfind("subtitleErrorBanner")
            out["banner"] = {
                "tone": str(banner.property("tone")),
                "title": str(banner.property("title")),
                "action": str(banner.property("actionText")),
            }
            QMetaObject.invokeMethod(banner, "actionTriggered")
            app.processEvents()
            out["banner_dismissed"] = {
                "calls": fake_subtitle.clear_notice_calls,
                "message": str(banner.property("message")),
            }

            # FR-4.4: never two primary buttons in one reachable state.
            def visible_primary_count():
                count = 0
                for item in item_walk(subtitles_tab()):
                    try:
                        variant = item.property("variant")
                    except (RuntimeError, TypeError):
                        continue
                    if variant != "primary":
                        continue
                    visible = True
                    cursor = item
                    while cursor is not None:
                        try:
                            if not bool(cursor.property("visible")):
                                visible = False
                                break
                        except (RuntimeError, TypeError):
                            visible = False
                            break
                        cursor = cursor.parentItem()
                    if visible:
                        count += 1
                return count

            out["primary_counts"] = {}
            for label, rendered, rendering, stale in (
                ("cues_ready", False, False, False),
                ("rendering", False, True, False),
                ("rendered", True, False, False),
                ("stale", True, False, True),
            ):
                fake_subtitle._rendered = rendered
                fake_subtitle.renderedChanged.emit()
                fake_subtitle._rendering = rendering
                fake_subtitle.renderingChanged.emit()
                fake_subtitle._stale = stale
                fake_subtitle.staleChanged.emit()
                app.processEvents()
                out["primary_counts"][label] = visible_primary_count()
            fake_subtitle._rendered = True
            fake_subtitle.renderedChanged.emit()
            fake_subtitle._rendering = False
            fake_subtitle.renderingChanged.emit()
            fake_subtitle._stale = False
            fake_subtitle.staleChanged.emit()
            app.processEvents()
            out["save_variant"] = str(
                ifind("subtitleCueSaveEditButton")[0].property("variant")
            )

            # FR-4.5: keyboard navigation, labels, and focus-follow.
            cue_list_item = sfind("subtitleCueList")
            cue_list_item.forceActiveFocus()
            pump(0.05)
            for _ in range(2):
                app.sendEvent(
                    cue_list_item,
                    QKeyEvent(
                        QEvent.Type.KeyPress,
                        Qt.Key.Key_Down,
                        Qt.KeyboardModifier.NoModifier,
                    ),
                )
            pump(0.05)
            out["cue_seeks"] = list(fake_subtitle.seek_calls)
            out["accessible_labels"] = {
                name: str(sfind(name).property("accessibleLabel"))
                for name in (
                    "subtitleModeCombo",
                    "subtitleRateSlider",
                    "subtitleMaxGapField",
                    "subtitleOffsetField",
                    "subtitleVideoMixCombo",
                    "subtitleVideoBgGainField",
                    "subtitleEmbedModeCombo",
                    "subtitleTranslateLanguageCombo",
                )
            }
            out["action_tooltips"] = {
                name: str(sfind(name).property("tooltipText"))
                for name in (
                    "subtitleRenderButton",
                    "subtitlePlayButton",
                    "subtitleStudioButton",
                    "subtitleExportMenuButton",
                    "subtitleTranscribeButton",
                    "subtitleRefineAsrButton",
                )
            }
            QMetaObject.invokeMethod(stage_switch, "activated", Q_ARG(str, "produce"))
            focus_size = (window.width(), window.height())
            window.setWidth(640)
            window.setHeight(420)
            pump(0.2)
            page_shell = sfind("subtitlesWorkspace")
            QMetaObject.invokeMethod(page_shell, "scrollToTop")
            pump(0.1)
            out["focus_scroll_before"] = float(page_shell.property("scrollContentY"))
            offset_field = sfind("subtitleOffsetField")
            QMetaObject.invokeMethod(
                page_shell, "ensureFocusVisible", Q_ARG("QVariant", offset_field)
            )
            pump(0.2)
            out["focus_scroll_after"] = float(page_shell.property("scrollContentY"))
            # The focus follower is bound to the Window itself (an unimported
            # `root.Window` leaves the Connections target undefined).
            followers = page_shell.findChildren(QObject, "pageFocusFollower")
            out["focus_follower_bound"] = bool(
                followers and followers[0].property("target") is not None
            )
            # Scrolled-page regression: a fully visible control must not move
            # the page. The old viewport/content-coordinate mix scrolled to the
            # item's viewport y (a jump to the top) whenever contentY > 0.
            scroll_view = sfind("pageScrollView")
            flick = scroll_view.property("contentItem")
            QMetaObject.invokeMethod(
                page_shell, "scrollToContentY", Q_ARG("QVariant", 100000)
            )
            pump(0.1)
            focus_before = float(flick.property("contentY"))
            candidate = None
            for item in item_walk(page_shell):
                if not item.objectName() or item.width() <= 0 or item.height() <= 0:
                    continue
                y_view = float(item.mapToItem(flick, 0, 0).y())
                if 0 <= y_view and y_view + item.height() <= float(flick.property("height")):
                    cursor = item.parent()
                    while cursor is not None and cursor is not page_shell:
                        cursor = cursor.parent()
                    if cursor is page_shell:
                        candidate = item
                        break
            if candidate is not None:
                QMetaObject.invokeMethod(
                    page_shell, "ensureFocusVisible", Q_ARG("QVariant", candidate)
                )
                pump(0.1)
            out["focus_visible_keeps_scroll"] = [
                focus_before,
                float(flick.property("contentY")),
                candidate.objectName() if candidate is not None else "",
            ]
            window.setWidth(focus_size[0])
            window.setHeight(focus_size[1])
            pump(0.1)

            # Video attachment + embed options live in the Source stage.
            QMetaObject.invokeMethod(stage_switch, "activated", Q_ARG(str, "source"))
            app.processEvents()

            def embed_state():
                combo = ifind("subtitleEmbedModeCombo")
                hint = ifind("subtitleEmbedHint")
                shown = bool(hint and hint[0].property("visible"))
                return (
                    bool(combo and combo[0].property("visible")),
                    int(combo[0].property("currentIndex")) if combo else -1,
                    str(hint[0].property("text"))[:12] if shown else "",
                )

            embed_states = [embed_state()]  # soft default: combo shown, no hint
            fake_subtitle.subtitleEmbedMode = "burn"
            app.processEvents()
            embed_states.append(embed_state())
            fake_subtitle.subtitleEmbedMode = "soft"
            fake_subtitle._soft_subtitles_supported = False  # an .avi source
            fake_subtitle.videoChanged.emit()
            app.processEvents()
            embed_states.append(embed_state())
            fake_subtitle.embedSubtitles = False
            app.processEvents()
            embed_states.append(embed_state())
            fake_subtitle._soft_subtitles_supported = True
            fake_subtitle.embedSubtitles = True
            app.processEvents()
            out["video_dubbing_controls"] = {
                "embed_states": embed_states,
                "import_video_btn": bool(ifind("subtitleImportVideoButton")),
                "video_bar_visible": bool(
                    ifind("subtitleVideoBar") and ifind("subtitleVideoBar")[0].property("visible")
                ),
                "speaker_bar_visible": speaker_bar_visible,
                "ai_bar_visible": ai_bar_visible,
                # Export actions live in the dock's export menu (FR-2.1): their
                # MenuItems exist as QObject children while the menu is closed,
                # but are not in the visual tree.
                "export_video_btn": bool(
                    subtitles_tab().findChildren(QObject, "subtitleExportVideoButton")
                ),
                "cue_edit_icon": cue_edit_icon,
                "popup_within_window": popup_within_window,
            }

            # FR-7.2 (Task 8.1): attaching a video re-checks ffmpeg; while it
            # is missing the source stage shows the install hint. The hint's
            # Settings action runs at the scenario's end (it loads Settings).
            def ffmpeg_hint():
                hint = ifind("subtitleFfmpegMissingHint")
                return (
                    bool(hint and hint[0].property("visible")),
                    str(hint[0].property("message")) if hint else "",
                )

            ffmpeg_hint_states = {"available": ffmpeg_hint()[0]}
            controller.ffmpeg_calls.clear()
            fake_subtitle._has_video = False
            fake_subtitle.videoChanged.emit()
            app.processEvents()
            controller.set_ffmpeg_status(available=False, ffmpeg="", ffprobe="")
            app.processEvents()
            ffmpeg_hint_states["no_video"] = ffmpeg_hint()[0]
            fake_subtitle._has_video = True
            fake_subtitle.videoChanged.emit()
            app.processEvents()
            ffmpeg_hint_states["refresh_calls"] = list(controller.ffmpeg_calls)
            ffmpeg_hint_states["missing"] = ffmpeg_hint()
            ffmpeg_hint_item = ifind("subtitleFfmpegMissingHint")[0]
            controller.set_ffmpeg_status(
                available=True, ffmpeg="/opt/homebrew/bin/ffmpeg",
                ffprobe="/opt/homebrew/bin/ffprobe",
            )
            app.processEvents()
            ffmpeg_hint_states["installed"] = ffmpeg_hint()[0]
            out["ffmpeg_hint"] = ffmpeg_hint_states

            # FR-7.2: no ASR backend can run → the controller's setup hint.
            def asr_hint():
                hint = ifind("subtitleAsrMissingHint")
                return (
                    bool(hint and hint[0].property("visible")),
                    str(hint[0].property("message")) if hint else "",
                )

            asr_hint_states = {"ready": asr_hint()[0]}
            controller._asr_setup_hint = "Chưa cài runtime whisper.cpp."
            controller.aiSettingsChanged.emit()
            app.processEvents()
            asr_hint_states["missing"] = asr_hint()
            asr_hint_item = ifind("subtitleAsrMissingHint")[0]
            refresh_before = controller.asr_refresh_calls
            fake_subtitle._has_video = False
            fake_subtitle.videoChanged.emit()
            app.processEvents()
            asr_hint_states["no_video"] = asr_hint()[0]
            fake_subtitle._has_video = True
            fake_subtitle.videoChanged.emit()
            app.processEvents()
            asr_hint_states["rechecks_on_attach"] = controller.asr_refresh_calls - refresh_before
            controller._asr_setup_hint = ""
            controller.aiSettingsChanged.emit()
            app.processEvents()
            out["asr_hint"] = asr_hint_states

            # FR-2.1: the action dock is pinned OUTSIDE the PageShell, and its
            # primary action stays inside the window at the 640×420 minimum.
            def inside_page_scroll(item):
                parent = item.parentItem()
                while parent is not None:
                    if parent.objectName() == "pageScrollView":
                        return True
                    parent = parent.parentItem()
                return False

            dock = sfind("subtitleActionDock")
            render_button = sfind("subtitleRenderButton")
            out["dock_in_scroll"] = inside_page_scroll(dock)
            out["dock_progress"] = bool(sfind("subtitleProgressBar"))
            out["dock_cancel"] = bool(sfind("subtitleExportCancelButton"))
            old_size = (window.width(), window.height())
            window.setWidth(640)
            window.setHeight(420)
            pump(0.1)
            center = render_button.mapToScene(
                QPointF(render_button.width() / 2, render_button.height() / 2)
            )
            out["render_visible_at_640"] = bool(
                render_button.property("visible")
                and 0 <= center.x() <= window.width()
                and 0 <= center.y() <= window.height()
            )
            # FR-2.5: window-keyed breakpoint (monotonic across the rail
            # switch at 800), wrapping speaker row, growing cue list, page cap.
            out["page_max_width"] = int(subtitles_tab().property("pageMaxWidth"))
            QMetaObject.invokeMethod(stage_switch, "activated", Q_ARG(str, "prepare"))
            pump(0.1)
            out["wide_by_window_width"] = []
            for width in (760, 820, 980, 1120):
                window.setWidth(width)
                pump(0.1)
                out["wide_by_window_width"].append(
                    bool(sfind("subtitleCard").property("wideLayout"))
                )
            window.setWidth(1120)
            window.setHeight(600)
            pump(0.1)
            cue_list = sfind("subtitleCueList")
            out["cue_scrollbar"] = bool(
                cue_list.findChildren(QObject, "subtitleCueScrollBar")
            )
            out["cue_height_short_window"] = float(cue_list.height())
            window.setWidth(640)
            window.setHeight(420)
            pump(0.1)
            out["speaker_picker_width_640"] = float(
                ifind("subtitleSpeakerVoicePicker")[0].width()
            )
            window.setWidth(1120)
            window.setHeight(900)
            pump(0.1)
            out["cue_height_tall_window"] = float(
                sfind("subtitleCueList").height()
            )
            window.setWidth(old_size[0])
            window.setHeight(old_size[1])
            pump(0.1)

            # FR-3.1/2.4/1.2 (video_preview_panel_20261028): video preview is
            # visible across all 3 stages when hasVideo is True, sits in the
            # right-hand column in Prepare & Produce at wide widths, auto-
            # collapses at 640×420 outside Source, hides when video is cleared,
            # and seeks on unrendered cue clicks.
            video_preview = sfind("subtitleVideoPreview")
            vis_by_stage = []
            for stg in ("source", "prepare", "produce"):
                QMetaObject.invokeMethod(stage_switch, "activated", Q_ARG(str, stg))
                app.processEvents()
                vis_by_stage.append(bool(video_preview.property("visible")))
            QMetaObject.invokeMethod(stage_switch, "activated", Q_ARG(str, "prepare"))
            pump(0.05)
            two_col_prepare = bool(video_preview.x() > sfind("subtitleCueList").x())
            window.setWidth(640)
            window.setHeight(420)
            pump(0.05)
            collapsed_at_640 = bool(video_preview.property("collapsed"))
            window.setWidth(old_size[0])
            window.setHeight(old_size[1])
            pump(0.05)
            QMetaObject.invokeMethod(stage_switch, "activated", Q_ARG(str, "produce"))
            pump(0.05)
            two_col_produce = bool(video_preview.x() > sfind("subtitleCueList").x())
            timing_below_video = bool(
                sfind("subtitleTimingPanel").y() > video_preview.y()
            )
            fake_subtitle._rendered = False
            fake_subtitle.renderedChanged.emit()
            app.processEvents()
            fake_subtitle.seekToCue(3)
            app.processEvents()
            unrendered_seek_ms = int(video_preview.property("displayPositionMs"))
            fake_subtitle._has_video = False
            fake_subtitle.videoChanged.emit()
            app.processEvents()
            hidden_no_video = not bool(video_preview.property("visible"))
            fake_subtitle._has_video = True
            fake_subtitle.videoChanged.emit()
            app.processEvents()
            out["video_preview"] = {
                "visible_by_stage": vis_by_stage,
                "two_col_prepare": two_col_prepare,
                "two_col_produce": two_col_produce,
                "timing_below_video": timing_below_video,
                "collapsed_at_640": collapsed_at_640,
                "unrendered_seek_ms": unrendered_seek_ms,
                "hidden_no_video": hidden_no_video,
            }

            # ── Task 5.2: click EVERY action once and observe the controller
            # call. FakeSubtitle records action_calls; the click() signal
            # invocation is the same path a user press takes. ──
            fake_subtitle._rendered = True
            fake_subtitle.renderedChanged.emit()
            fake_subtitle._rendering = False
            fake_subtitle.renderingChanged.emit()
            fake_subtitle._exporting = False
            fake_subtitle.exportingChanged.emit()
            fake_subtitle._has_video = True
            fake_subtitle.videoChanged.emit()
            fake_subtitle.action_calls.clear()
            QMetaObject.invokeMethod(stage_switch, "activated", Q_ARG(str, "prepare"))
            app.processEvents()

            # Inline cue edit: open the row editor, type, save.
            click_item(ifind("subtitleCueEditButton")[0])
            app.processEvents()
            cue_field = ifind("subtitleCueEditField")[0]
            cue_field.setProperty("text", "Câu phụ đề đã sửa")
            click_item(ifind("subtitleCueSaveEditButton")[0])
            app.processEvents()

            # Ordered AI actions.
            click_item(sfind("subtitleRefineAsrButton"))
            click_item(sfind("subtitleTranslateDubButton"))
            click_item(sfind("subtitleFitTimingButton"))
            app.processEvents()
            # Cancel AI while a task is running (the only enabled state).
            fake_subtitle._ai_busy = True
            fake_subtitle.aiBusyChanged.emit()
            app.processEvents()
            click_item(sfind("subtitleCancelAiButton"))
            app.processEvents()
            fake_subtitle._ai_busy = False
            fake_subtitle.aiBusyChanged.emit()
            app.processEvents()

            # Speaker bar actions.
            click_item(sfind("subtitleDiarizeButton"))
            click_item(ifind("subtitleSpeakerSampleButton")[0])
            click_item(ifind("subtitleCloneSpeakerButton")[0])
            QMetaObject.invokeMethod(
                ifind("subtitleSpeakerVoicePicker")[0],
                "voiceActivated",
                Q_ARG(str, "voice_en_02"),
            )
            app.processEvents()

            # Source stage: ASR + clear attachment.
            QMetaObject.invokeMethod(stage_switch, "activated", Q_ARG(str, "source"))
            app.processEvents()
            click_item(sfind("subtitleTranscribeButton"))
            click_item(sfind("subtitleClearVideoButton"))
            app.processEvents()
            fake_subtitle._has_video = True
            fake_subtitle.videoChanged.emit()
            app.processEvents()

            # Dock: render, cancel render, play, three exports, cancel export,
            # and "new project" (clear).
            QMetaObject.invokeMethod(stage_switch, "activated", Q_ARG(str, "produce"))
            app.processEvents()
            click_item(sfind("subtitleRenderButton"))
            app.processEvents()
            fake_subtitle._rendering = True
            fake_subtitle.renderingChanged.emit()
            app.processEvents()
            click_item(sfind("subtitleCancelButton"))
            app.processEvents()
            fake_subtitle._rendering = False
            fake_subtitle.renderingChanged.emit()
            app.processEvents()
            click_item(sfind("subtitlePlayButton"))
            app.processEvents()

            def overlay_named(name):
                return [
                    item
                    for item in item_walk(window.contentItem())
                    if item.objectName() == name and item.isVisible()
                ]

            export_calls = []
            for name in (
                "subtitleExportWavButton",
                "subtitleExportSrtButton",
                "subtitleExportVideoButton",
            ):
                click_item(sfind("subtitleExportMenuButton"))
                pump(0.1)
                items = overlay_named(name)
                export_calls.append(bool(items))
                if items:
                    click_item(items[0])
                pump(0.1)
            out["export_menu_clicks"] = export_calls

            fake_subtitle._exporting = True
            fake_subtitle.exportingChanged.emit()
            app.processEvents()
            click_item(sfind("subtitleExportCancelButton"))
            app.processEvents()
            fake_subtitle._exporting = False
            fake_subtitle.exportingChanged.emit()
            app.processEvents()

            click_item(sfind("subtitleNewProjectButton"))
            app.processEvents()

            # Projects: open one saved project, delete another through the
            # confirm dialog.
            click_item(sfind("subtitleProjectsButton"))
            pump(0.1)
            open_btns = overlay_named("subtitleOpenProjectButton")
            out["project_rows_visible"] = len(open_btns)
            openable = [btn for btn in open_btns if bool(btn.property("enabled"))]
            if openable:
                click_item(openable[0])
                pump(0.1)
            click_item(sfind("subtitleProjectsButton"))
            pump(0.1)
            delete_btns = [
                item
                for item in item_walk(window.contentItem())
                if item.objectName() == "subtitleDeleteProjectButton" and item.isVisible()
            ]
            if delete_btns:
                click_item(delete_btns[-1])
                pump(0.1)
                confirm = sfind("subtitleDeleteProjectConfirmButton")
                click_item(confirm)
                pump(0.1)

            # Task 6.3: projectsDialog stays bounded at 640×420, scrolls when
            # populated with many projects, and keeps footer Close on screen.
            saved_projects = list(fake_subtitle._projects)
            fake_subtitle._projects = [
                {
                    "id": f"proj_{idx:02d}",
                    "title": f"Dự án thử nghiệm {idx + 1}",
                    "cueCount": idx + 5,
                    "rendered": idx % 2 == 0,
                    "active": idx == 0,
                    "modifiedAt": "2026-11-27T00:00:00",
                }
                for idx in range(16)
            ]
            fake_subtitle.projectsChanged.emit()
            window.setWidth(640)
            window.setHeight(420)
            pump(0.1)
            click_item(sfind("subtitleProjectsButton"))
            pump(0.1)
            window.grabWindow()
            app.processEvents()
            proj_dlg = sfind("subtitleProjectsDialog")
            proj_scroll = overlay_named("subtitleProjectsScrollView")[0]
            proj_bar = overlay_named("subtitleProjectsScrollBar")[0]
            proj_close = overlay_named("subtitleCloseProjectsButton")[0]
            close_pos = proj_close.mapToScene(QPointF(0, 0))
            out["projects_dialog_640"] = {
                "dialog_height": float(proj_dlg.property("height")),
                "viewport_height": float(window.height()),
                "scroll_height": float(proj_scroll.property("height")),
                "scroll_content_height": float(proj_scroll.property("contentHeight")),
                "scrollbar_visible": bool(proj_bar.property("visible")),
                "close_in_viewport": bool(
                    proj_close.isVisible()
                    and close_pos.x() >= -0.5
                    and close_pos.y() >= -0.5
                    and close_pos.x() + float(proj_close.width()) <= float(window.width()) + 0.5
                    and close_pos.y() + float(proj_close.height()) <= float(window.height()) + 0.5
                ),
            }
            click_item(proj_close)
            pump(0.1)
            out["projects_dialog_640"]["closed_by_footer"] = not bool(
                proj_dlg.property("visible")
            )
            fake_subtitle._projects = saved_projects
            fake_subtitle.projectsChanged.emit()
            window.setWidth(old_size[0])
            window.setHeight(old_size[1])
            pump(0.1)

            out["action_calls"] = dict(fake_subtitle.action_calls)
            out["opened_project"] = getattr(fake_subtitle, "opened_project", "")
            out["removed_project"] = getattr(fake_subtitle, "removed_project", "")

            # Last (it loads the Settings page): every Subtitles link to
            # Settings lands on Mô hình — the first while the page is still
            # loading (the section waits for the Loader), then once loaded.
            def settings_tab_now():
                found = window.findChildren(QObject, "settingsTab")
                return found[0] if found else None

            def open_settings_from(trigger):
                bridge.setCurrentTab("subtitles")
                app.processEvents()
                if settings_tab_now() is not None:
                    settings_tab_now().setProperty("currentSection", "general")
                trigger()
                wait_for(
                    lambda: settings_tab_now() is not None
                    and settings_tab_now().property("currentSection") == "models"
                )
                page = settings_tab_now()
                return [
                    str(bridge.property("currentTab")),
                    str(page.property("currentSection")) if page is not None else "",
                ]

            out["settings_links"] = {
                "asr_hint": open_settings_from(
                    lambda: QMetaObject.invokeMethod(asr_hint_item, "actionTriggered")
                ),
                "ai_settings_button": open_settings_from(
                    lambda: click_item(sfind("subtitleAiSettingsButton"))
                ),
                "ffmpeg_hint": open_settings_from(
                    lambda: QMetaObject.invokeMethod(ffmpeg_hint_item, "actionTriggered")
                ),
            }

            results["srt_surface"] = out

        elif scenario == "clone_group":
            # ONE window walks the whole Cloning surface in dependency order:
            # contract + consent gate (VieNeu, before any consent) -> the
            # fixed-speaker CustomVoice branch -> consent accepted -> clip/name
            # gating + busy lock -> denoise preview -> remove -> enroll -> the
            # Qwen Base branch (reference transcript required).
            bridge.setVoicesView("clone")
            bridge.setCurrentTab("voices")
            app.processEvents()
            notice = cfind("cloneCapabilityNotice")
            consent = cfind("consentPanel")
            panel = cfind("clonePanel")

            def rows(name):
                return [i.property("text") for i in ifind(name)]

            gate, gating, denoise, remove, flow, cap = {}, {}, {}, {}, {}, {}
            results["clone_gate"] = gate
            results["clone_disabled"] = gating
            results["clone_denoise"] = denoise
            results["clone_remove"] = remove
            results["clone_flow"] = flow
            results["clone_capability"] = cap

            # ── contract + consent gate (default VieNeu profile) ──
            names = {o.objectName() for o in cloning_tab().findChildren(QObject)}
            names.add(cloning_tab().objectName())
            required = {
                "cloningTab", "consentPanel", "consentAcceptButton", "clonePanel",
                "clipPathLabel", "clipBrowseButton", "clipDialog", "denoiseCheck",
                "denoiseButton", "previewPlayButton", "voiceNameField", "cloneButton",
                "clonedVoiceList", "errorLabel", "progressBar",
            }
            gate["missing"] = sorted(required - names)
            gate["header_found"] = any(
                o.property("text") == "Sao chép giọng nói"
                for o in cloning_tab().findChildren(QObject)
            )
            gate["consent_visible"] = consent.property("visible")
            gate["clone_visible"] = panel.property("visible")
            # FR-4.7 legal-warning copy: consent of the person actually being
            # cloned + lawful-use responsibility (CloningTab "consentText").
            gate["consent_text_found"] = any(
                "người được sao chép" in (o.property("text") or "")
                for o in cloning_tab().findChildren(QObject)
            )

            # ── Qwen CustomVoice (checked BEFORE any consent): fixed speakers,
            # so no enrollment is offered — the notice names the profile, and
            # neither the consent gate nor the workspace appears. ──
            controller._engine_profile = "qwen_custom_0_6b"
            controller._engine_profile_label = "Qwen3-TTS CustomVoice 0.6B"
            controller._profile_clones = []
            controller.engineProfileChanged.emit()
            controller.engineProfilesChanged.emit()
            controller.profileCatalogChanged.emit()
            app.processEvents()
            cap["customvoice"] = {
                "notice_visible": bool(notice.property("visible")),
                "reason": cfind("cloneCapabilityReason").property("text"),
                "panel_hidden": not bool(panel.property("visible")),
                "consent_hidden": not bool(consent.property("visible")),
                "rows": rows("clonedVoiceName"),
            }

            # ── VieNeu: enrollment is offered again, needs no transcript, keeps
            # reference cleanup, and the rows belong to this profile. ──
            controller._engine_profile = "vieneu"
            controller._engine_profile_label = "VieNeu-TTS v3 Turbo"
            controller._profile_clones = [
                {"id": "my_clone", "label": "my_clone", "transcript": ""},
            ]
            controller.engineProfileChanged.emit()
            controller.engineProfilesChanged.emit()
            controller.profileCatalogChanged.emit()
            app.processEvents()
            cap["vieneu"] = {
                "notice_hidden": not bool(notice.property("visible")),
                "consent_visible": bool(consent.property("visible")),
                "panel_hidden": not bool(panel.property("visible")),
                "transcript_hidden": not bool(cfind("cloneTranscriptLabel").property("visible")),
                "cleanup_visible": bool(cfind("denoiseCheck").property("visible")),
                "cleanup_note_hidden": not bool(cfind("referenceCleanupNote").property("visible")),
            }

            # The panel stays hidden until acknowledgeConsent() is recorded and
            # flips consentGiven.
            cfind("consentAcceptButton").click()
            app.processEvents()
            gate["consent_calls"] = controller.consent_calls
            gate["consent_visible_after"] = consent.property("visible")
            gate["clone_visible_after"] = panel.property("visible")
            cap["vieneu"]["panel_visible"] = bool(panel.property("visible"))
            # Read again now that the workspace is on screen: `visible` is the
            # effective value, so a hidden panel would report every control
            # inside it hidden regardless of its own binding.
            cap["vieneu"]["cleanup_visible_after"] = bool(
                cfind("denoiseCheck").property("visible"))
            cap["vieneu"]["rows"] = rows("clonedVoiceName")
            cap["vieneu"]["row_profiles"] = rows("clonedVoiceProfile")

            # ── clip / name gating (shared by denoise and clone) ──
            denoise_btn = cfind("denoiseButton")
            preview_btn = cfind("previewPlayButton")
            clone_btn = cfind("cloneButton")
            name_field = cfind("voiceNameField")
            clip_label = cfind("clipPathLabel")
            clip_path = str(tmp / "ref.wav")

            gating["denoise_disabled_no_clip"] = not denoise_btn.property("enabled")
            gating["clone_disabled_no_clip"] = not clone_btn.property("enabled")
            denoise["denoise_disabled_no_clip"] = gating["denoise_disabled_no_clip"]
            denoise["preview_hidden"] = not preview_btn.property("visible")

            # The dialog's onAccepted entry point (native dialogs are unreliable
            # headless — same QMetaObject idiom as createTab.importPath).
            flow["invoked"] = QMetaObject.invokeMethod(
                cloning_tab(), "selectClip", Q_ARG("QVariant", clip_path)
            )
            app.processEvents()
            flow["clip_label"] = clip_label.property("text")
            gating["denoise_enabled_with_clip"] = denoise_btn.property("enabled")
            denoise["denoise_enabled_with_clip"] = gating["denoise_enabled_with_clip"]
            denoise["clip_label"] = flow["clip_label"]
            # Clip set but empty (or whitespace-only) name → clone still disabled.
            gating["clone_disabled_empty_name"] = not clone_btn.property("enabled")
            flow["clone_disabled_no_name"] = gating["clone_disabled_empty_name"]
            name_field.setProperty("text", "   ")
            app.processEvents()
            gating["clone_disabled_whitespace_name"] = not clone_btn.property("enabled")
            name_field.setProperty("text", "Giọng đọc truyện")
            app.processEvents()
            gating["clone_enabled"] = clone_btn.property("enabled")
            flow["clone_enabled"] = gating["clone_enabled"]

            # Busy locks every action (shared busy/progress contract) and
            # CloningTab's AppProgressBar gates indeterminateRunning on
            # visible && indeterminate (Task 6.1).
            progress = cfind("progressBar")
            gating["progress_is_app_progress_bar"] = (
                progress.property("indeterminateRunning") is not None
            )
            gating["progress_indet_running_hidden"] = bool(
                progress.property("indeterminateRunning")
            )
            controller.busy = True
            app.processEvents()
            gating["clone_disabled_busy"] = not clone_btn.property("enabled")
            gating["denoise_disabled_busy"] = not denoise_btn.property("enabled")
            gating["busy_label_visible"] = cfind("cloneBusyLabel").property("visible")
            gating["progress_visible_busy"] = progress.property("visible")
            gating["progress_indeterminate_busy"] = progress.property("indeterminate")
            gating["progress_indet_running_busy"] = bool(
                progress.property("indeterminateRunning")
            )
            controller.progress = 0.5
            app.processEvents()
            gating["progress_indet_running_determinate"] = bool(
                progress.property("indeterminateRunning")
            )
            controller.progress = 0.0
            controller.busy = False
            app.processEvents()
            gating["progress_indet_running_after_idle"] = bool(
                progress.property("indeterminateRunning")
            )

            # ── denoise preview ──
            denoise_btn.click()
            app.processEvents()
            denoise["denoise_calls"] = controller.denoise_calls
            # Async completion lands in previewPath → the play button appears.
            preview = str(tmp / "preview.wav")
            controller.previewPath = preview
            app.processEvents()
            denoise["preview_path"] = preview
            denoise["preview_visible"] = preview_btn.property("visible")
            denoise["preview_enabled"] = preview_btn.property("enabled")
            preview_btn.click()
            app.processEvents()
            denoise["playback_played"] = playback.played
            # Shared error contract mirrors the other tabs.
            controller.errorText = "Lỗi tạo giọng: tệp tham chiếu không hợp lệ"
            app.processEvents()
            denoise["error_visible"] = cfind("errorLabel").property("visible")
            denoise["error_text"] = cfind("errorLabel").property("text")
            controller.errorText = ""
            app.processEvents()

            # ── remove: the cloned catalog group ("my_clone" from the seed
            # catalog) renders a row whose Xóa button wires removeVoice(name),
            # behind a confirm dialog ──
            remove_buttons = ifind("cloneRemoveButton")
            remove["rows_before"] = rows("clonedVoiceName")
            click_item(remove_buttons[0])
            app.processEvents()
            remove["confirm_visible"] = cfind("cloneRemoveConfirmDialog").property("visible")
            remove["remove_calls_before_confirm"] = list(controller.remove_voice_calls)
            click_item(cfind("cloneRemoveConfirmButton"))
            app.processEvents()
            remove["remove_calls_after_confirm"] = list(controller.remove_voice_calls)
            remove["rows_after"] = rows("clonedVoiceName")

            # ── enroll: addVoice(trimmed name, selected clip, denoise,
            # transcript) — the capability-required reference text, "" on VieNeu;
            # voicesChanged re-renders the existing + newly enrolled rows ──
            clone_btn.click()
            app.processEvents()
            flow["add_voice_calls"] = [list(c) for c in controller.add_voice_calls]
            flow["row_names"] = rows("clonedVoiceName")

            # ── Qwen Base: enrollment returns WITH the reference transcript the
            # capability table requires, and without denoise (a Qwen enrollment
            # stores the reference as given). A clone enrolled on another
            # profile is not offered here. ──
            controller._engine_profile = "qwen_base_0_6b"
            controller._engine_profile_label = "Qwen3-TTS Base 0.6B"
            # The switch republishes the ACTIVE profile's catalogs: VieNeu's
            # clone is not in the Base profile's store.
            controller._profile_clones = []
            controller.engineProfileChanged.emit()
            controller.engineProfilesChanged.emit()
            controller.profileCatalogChanged.emit()
            app.processEvents()
            transcript = cfind("cloneTranscriptField")
            QMetaObject.invokeMethod(
                cloning_tab(), "selectClip", Q_ARG("QVariant", clip_path)
            )
            name_field.setProperty("text", "Giọng Base")
            app.processEvents()
            cap["base"] = {
                "notice_hidden": not bool(notice.property("visible")),
                "panel_visible": bool(panel.property("visible")),
                "transcript_visible": bool(cfind("cloneTranscriptLabel").property("visible")),
                "transcript_hint": cfind("cloneTranscriptHint").property("text"),
                "cleanup_hidden": not bool(cfind("denoiseCheck").property("visible")),
                "cleanup_note": cfind("referenceCleanupNote").property("text"),
                "rows": rows("clonedVoiceName"),
            }
            cap["base"]["clone_disabled_without_transcript"] = not clone_btn.property("enabled")
            cap["base"]["clone_reason"] = clone_btn.property("disabledReason")
            transcript.setProperty("text", "xin chào thế giới")
            app.processEvents()
            cap["base"]["clone_enabled_with_transcript"] = clone_btn.property("enabled")
            clone_btn.click()
            app.processEvents()
            cap["base"]["add_voice_calls"] = [
                list(call) for call in controller.add_voice_calls[1:]
            ]
            cap["base"]["rows_after"] = rows("clonedVoiceName")
            cap["base"]["row_profiles_after"] = rows("clonedVoiceProfile")

        elif scenario == "voices_library":
            # Giọng đọc library (Task 3.5 / AC-5) over the REAL 20-preset
            # catalog, grouped exactly as AppController._build_voices does.
            from vienetts_app.core.engine import preset_voices
            from vienetts_app.ui import controller as controller_module

            grouped = {"Bắc": [], "Trung": [], "Nam": []}
            for entry in preset_voices():
                region = controller_module._parse_region(entry["description"])
                grouped[region].append(
                    {"id": entry["name"], "label": controller_module._display_label(entry, region)}
                )
            controller._voices = [
                {"id": region, "label": region, "voices": grouped[region]}
                for region in ("Bắc", "Trung", "Nam")
            ] + [{"id": "cloned", "label": "Đã sao chép",
                  "voices": [{"id": "my_clone", "label": "my_clone"}]}]
            controller.voicesChanged.emit()
            bridge.setVoicesView("library")
            bridge.setCurrentTab("voices")
            app.processEvents()
            lib = {"catalog_sizes": {k: len(v) for k, v in grouped.items()}}
            results["voices_lib"] = lib
            voices_tab = find("voicesTab")

            def vfind(name):
                return voices_tab.findChildren(QObject, name)[0]

            def shown(name, root=None):
                # Repeater delegates: visual-tree walk, effectively visible only.
                items = item_walk(root) if root is not None else item_walk(voices_tab)
                out_items = []
                for item in items:
                    if item.objectName() != name:
                        continue
                    node, visible = item, True
                    while node is not None:
                        if not node.isVisible():
                            visible = False
                            break
                        node = node.parentItem()
                    if visible:
                        out_items.append(item)
                # Reading order (the walk itself is a stack: reversed).
                def position(item):
                    point = item.mapToScene(QPointF(0, 0))
                    return (round(point.y()), round(point.x()))
                return sorted(out_items, key=position)

            def groups():
                return {
                    g.property("groupKey"): [
                        r.property("voiceId") for r in shown("voicesRow", g)
                    ]
                    for g in shown("voicesGroup")
                }

            def clones():
                section = vfind("voicesClonedSection")
                if not section.property("visible"):
                    return None
                return [r.property("voiceId") for r in shown("voicesRow", section)]

            def row_for(voice_id):
                (row,) = [r for r in shown("voicesRow") if r.property("voiceId") == voice_id]
                return row

            def in_row(voice_id, name):
                (item,) = shown(name, row_for(voice_id))
                return item

            def segment(value):
                (item,) = [s for s in shown("voicesGenderFilter_" + value)]
                return item

            def style_chip(key):
                (item,) = [c for c in shown("voicesStyleChip") if c.property("styleKey") == key]
                return item

            lib["library_visible"] = bool(vfind("voicesLibrary").property("visible"))
            lib["clone_hidden"] = not bool(find("cloningTab").property("visible"))
            lib["group_order"] = [g.property("groupKey") for g in shown("voicesGroup")]
            lib["group_titles"] = [g.property("title") for g in shown("voicesGroup")]
            lib["groups"] = groups()
            lib["clones"] = clones()
            lib["row_name"] = in_row("Mai Anh", "voicesRowName").property("text")
            lib["row_persona"] = in_row("Mai Anh", "voicesRowPersona").property("text")
            lib["style_keys"] = [c.property("styleKey") for c in shown("voicesStyleChip")]

            # Gender + style filters narrow the presets; clones (no persona)
            # follow the search only.
            click_item(segment("Nữ"))
            app.processEvents()
            lib["female"] = groups()
            lib["female_genders"] = sorted(
                {r.property("gender") for r in shown("voicesRow")
                 if r.property("voiceId") != "my_clone"})
            lib["female_clones"] = clones()
            click_item(style_chip("tin tức"))
            app.processEvents()
            lib["female_news"] = groups()
            click_item(segment("all"))
            click_item(style_chip(""))
            app.processEvents()
            lib["reset_total"] = sum(len(v) for v in groups().values())

            # Search: accent-insensitive, across name and persona.
            search = vfind("voicesSearchField")
            search.setProperty("text", "Ngọc")
            app.processEvents()
            lib["search_accented"] = groups()
            lib["search_clones"] = clones()
            search.setProperty("text", "ngoc")
            app.processEvents()
            lib["search_plain"] = groups()
            search.setProperty("text", "zzz")
            app.processEvents()
            lib["no_results_visible"] = bool(vfind("voicesNoResults").property("visible"))
            click_item(vfind("voicesClearFilters"))
            app.processEvents()
            lib["cleared"] = [search.property("text"), sum(len(v) for v in groups().values())]
            lib["no_results_hidden"] = not bool(vfind("voicesNoResults").property("visible"))

            # Task 6.3: focused typing debounces via voicesSearchDebounce
            # (150 ms) while clearing ("") updates searchText immediately.
            debounce = vfind("voicesSearchDebounce")
            lib["debounce_found"] = debounce is not None
            lib["debounce_interval"] = int(debounce.property("interval"))
            window.show()
            window.requestActivate()
            app.processEvents()
            search.forceActiveFocus()
            app.processEvents()
            lib["debounce_search_focused"] = bool(search.property("activeFocus"))
            search.setProperty("text", "Ngọc")
            app.processEvents()
            lib["debounce_running_on_type"] = bool(debounce.property("running"))
            lib["debounce_text_immediate"] = str(voices_tab.property("searchText"))
            wait_for(lambda: str(voices_tab.property("searchText")) == "Ngọc", 1500)
            lib["debounce_text_after_timer"] = str(voices_tab.property("searchText"))
            lib["debounce_stopped_after_timer"] = not bool(debounce.property("running"))
            search.setProperty("text", "")
            app.processEvents()
            lib["debounce_text_immediate_clear"] = str(voices_tab.property("searchText"))
            lib["debounce_stopped_on_clear"] = not bool(debounce.property("running"))

            # Audition per row (toggle semantics live in the controller).
            click_item(in_row("Mai Anh", "voicesRowAudition"))
            app.processEvents()
            lib["audition_calls"] = list(controller.audition_calls)
            controller.stopAudition()
            click_item(in_row("my_clone", "voicesRowAudition"))
            app.processEvents()
            lib["clone_audition_calls"] = controller.audition_calls[-1:]
            controller.stopAudition()

            # "Đặt làm mặc định" writes default_voice; the row shows it.
            lib["default_before"] = controller.defaultVoice
            click_item(in_row("Ngọc Huyền", "voicesRowSetDefault"))
            app.processEvents()
            lib["default_after"] = controller.defaultVoice
            lib["default_checked"] = bool(
                in_row("Ngọc Huyền", "voicesRowSetDefault").property("checked"))
            lib["other_checked"] = bool(
                in_row("Mai Anh", "voicesRowSetDefault").property("checked"))
            lib["default_summary"] = vfind("voicesDefaultSummary").property("text")
            click_item(in_row("my_clone", "voicesRowSetDefault"))
            app.processEvents()
            lib["default_clone"] = controller.defaultVoice

            # "Tạo giọng mới" opens the cloning flow inside Giọng đọc; every
            # cloning objectName still resolves under the voices page.
            click_item(vfind("voicesCreateButton"))
            app.processEvents()
            lib["create_view"] = [bridge.currentTab, bridge.voicesView]
            lib["clone_shown"] = bool(find("cloningTab").property("visible"))
            lib["library_hidden"] = not bool(vfind("voicesLibrary").property("visible"))
            names = {o.objectName() for o in voices_tab.findChildren(QObject)}
            lib["clone_names_missing"] = sorted(
                {"cloningTab", "consentPanel", "consentAcceptButton", "consentText",
                 "clonePanel", "clipBrowseButton", "voiceNameField", "cloneButton",
                 "clonedVoiceList"} - names)
            lib["consent_visible"] = bool(vfind("consentPanel").property("visible"))
            # Task 3.6: the clone view reads as part of Giọng đọc — ONE header
            # row carrying the way back, and the on-device privacy claim stays
            # on screen past the consent gate.
            clone_page = find("cloningTab")
            back = vfind("voicesBackButton")
            headers = [
                t for t in shown("pageHeaderTitle", clone_page)
            ]
            lib["clone_headers"] = [t.property("text") for t in headers]
            back_mid = back.mapToScene(QPointF(0, back.height() / 2)).y()
            title_mid = headers[0].mapToScene(QPointF(0, headers[0].height() / 2)).y()
            lib["back_in_header_row"] = abs(back_mid - title_mid) <= 4
            privacy = vfind("clonePrivacyNote")
            lib["privacy"] = [bool(privacy.property("visible")), privacy.property("text")]
            controller.acknowledgeConsent()
            app.processEvents()
            lib["privacy_after_consent"] = bool(privacy.property("visible"))
            click_item(back)
            app.processEvents()
            lib["back_view"] = bridge.voicesView
            lib["back_library"] = bool(vfind("voicesLibrary").property("visible"))

            # Picking for Tạo giọng đọc (FR-3.3): "Đổi giọng…" opens the
            # library in pick mode — every row offers "Dùng giọng này", which
            # selects the voice in the Create dock and returns there.
            create_tab = find("createTab")
            bridge.setCurrentTab("create")
            app.processEvents()
            click_item(find("inspectorChangeVoiceButton"))
            app.processEvents()
            total_rows = len(shown("voicesRow"))
            pick = {
                "view": [bridge.currentTab, bridge.voicesView],
                "banner": bool(vfind("voicesPickBanner").property("visible")),
                "use_buttons": len(shown("voicesRowUse")),
                "rows": total_rows,
                "set_default_buttons": len(shown("voicesRowSetDefault")),
                "create_voice_before": create_tab.property("currentVoice"),
            }
            click_item(in_row("Mai Anh", "voicesRowUse"))
            app.processEvents()
            pick["after_use"] = [bridge.currentTab, create_tab.property("currentVoice"),
                                 find("inspectorVoiceName").property("text")]
            pick["default_untouched"] = controller.defaultVoice
            # Plain navigation (the sidebar) shows the library without it.
            bridge.setCurrentTab("voices")
            app.processEvents()
            pick["plain_use_buttons"] = len(shown("voicesRowUse"))
            pick["plain_banner"] = bool(vfind("voicesPickBanner").property("visible"))
            pick["plain_set_default_buttons"] = len(shown("voicesRowSetDefault"))
            # Cancel returns to Create with the voice unchanged.
            bridge.setCurrentTab("create")
            app.processEvents()
            click_item(find("inspectorChangeVoiceButton"))
            app.processEvents()
            pick["current_checked"] = bool(in_row("Mai Anh", "voicesRowUse").property("checked"))
            click_item(vfind("voicesPickCancel"))
            app.processEvents()
            pick["after_cancel"] = [bridge.currentTab, create_tab.property("currentVoice")]
            bridge.setCurrentTab("voices")
            app.processEvents()
            pick["cancel_cleared"] = len(shown("voicesRowUse")) == 0
            lib["pick"] = pick

            # Qwen CustomVoice: the capability table's pinned speakers replace
            # the VieNeu catalog; no persona filters, no default-voice action
            # (that setting is VieNeu's), and no clone section (cannot clone).
            controller._engine_profile = "qwen_custom_0_6b"
            controller._engine_profile_label = "Qwen3-TTS CustomVoice 0.6B"
            controller._profile_voices = [
                {"id": "Vivian", "label": "Vivian", "description": "",
                 "nativeLanguage": "Chinese", "languages": []},
                {"id": "Ryan", "label": "Ryan", "description": "",
                 "nativeLanguage": "English", "languages": []},
            ]
            controller._profile_clones = []
            controller.engineProfileChanged.emit()
            controller.engineProfilesChanged.emit()
            controller.profileCatalogChanged.emit()
            app.processEvents()
            lib["custom"] = {
                "groups": groups(),
                "titles": [g.property("title") for g in shown("voicesGroup")],
                "gender_filter_visible": bool(vfind("voicesGenderFilter").property("visible")),
                "set_default_buttons": len(shown("voicesRowSetDefault")),
                "default_note_visible": bool(vfind("voicesDefaultNote").property("visible")),
                "default_note": vfind("voicesDefaultNote").property("text"),
                "clones": clones(),
                "create_enabled": bool(vfind("voicesCreateButton").property("enabled")),
            }
            click_item(in_row("Ryan", "voicesRowAudition"))
            app.processEvents()
            lib["custom"]["audition"] = controller.audition_calls[-1:]
            controller.stopAudition()

            # Qwen Base: only its own enrolled clones — none yet, then one.
            controller._engine_profile = "qwen_base_0_6b"
            controller._engine_profile_label = "Qwen3-TTS Base 0.6B"
            controller._profile_voices = []
            controller._profile_clones = []
            controller.engineProfileChanged.emit()
            controller.engineProfilesChanged.emit()
            controller.profileCatalogChanged.emit()
            app.processEvents()
            lib["base_empty"] = {
                "groups": groups(),
                "empty_visible": bool(vfind("voicesEmptyNotice").property("visible")),
                "clones": clones(),
            }
            lib["base_empty_reason"] = vfind("voicesEmptyNotice").property("message")
            controller._profile_clones = [
                {"id": "clone_1", "label": "Giọng của tôi", "transcript": "xin chào"}
            ]
            controller.profileCatalogChanged.emit()
            app.processEvents()
            lib["base_clone"] = {
                "groups": groups(),
                "empty_hidden": not bool(vfind("voicesEmptyNotice").property("visible")),
                "clones": clones(),
            }

        elif scenario == "settings_group":
            bridge.setCurrentTab("settings")
            settings_tab = find("settingsTab")
            present = {o.objectName() for o in settings_tab.findChildren(QObject)}
            required = {
                "backendCombo", "detectedEngineLabel", "precisionCombo",
                "modelRepoField",
                "settingsDefaultVoiceValue", "settingsDefaultVoiceLink", "outputDirLabel",
                "outputDirBrowseButton", "temperatureSpin",
                "speedSpin", "silencePSpin",
                "themeCombo",
                "languageCombo", "errorLabel",
                "checkUpdatesButton", "updateBanner", "updateErrorLabel",
                "downloadUpdateButton", "viewReleaseButton",
                "otherPlatformsToggle", "otherPlatformsList",
                "settingsSupportCard", "supportKofiButton",
                # Engine profile + Qwen install surface (Task 6.1).
                "engineProfileCard", "engineProfileCombo", "languagePickerCombo",
                "qwenDeviceCard", "qwenDeviceResolvedLabel",
                "qwenRuntimeCard", "qwenRuntimeInstallButton",
                "qwenRuntimeImportButton", "qwenRuntimeStorageLabel",
                "qwenModelCard", "qwenSharedStorageLabel", "qwenModelOpenDirButton",
            }
            out["all_present"] = required <= present
            out["detected_note"] = settings_tab.findChildren(
                QObject, "detectedEngineLabel"
            )[0].property("text")
            # FR-4.2: the page opens on Chung; every "Nâng cao" row of the
            # Engine section starts collapsed (CUDA rows only auto-expand on a
            # state that needs them — none at the controller defaults).
            out["default_section"] = settings_tab.property("currentSection")
            settings_section("engine")
            out["advanced_collapsed"] = {
                name: not settings_disclosure(name)[1].property("expanded")
                for name in (
                    "precisionDisclosureToggle", "cudaRuntimeToggle",
                    "cudaRuntimeDetailsToggle", "qwenDeviceToggle",
                )
            }
            out["precision_hidden_collapsed"] = not settings_tab.findChildren(
                QObject, "precisionCombo"
            )[0].property("visible")

            results["settings_load"] = out
            out = {"scenario": "settings_update_states"}
            bridge.setCurrentTab("settings")
            settings_tab = settings_section("updates")

            # ── error state FIRST: with no availability the error label owns
            # the card (its visibility gate is `updateError !== "" &&
            # !updateAvailable`) ──
            controller._update_error = "dns down"
            controller.updateInfoChanged.emit()
            app.processEvents()
            out["error"] = {
                "error_visible": settings_tab.findChildren(
                    QObject, "updateErrorLabel"
                )[0].property("visible"),
                "banner_hidden": not settings_tab.findChildren(
                    QObject, "updateBanner"
                )[0].property("visible"),
                "download_hidden": not settings_tab.findChildren(
                    QObject, "downloadUpdateButton"
                )[0].property("visible"),
            }

            # ── then a completed check: sticky availability suppresses the
            # error label, so no extra reset is needed between the two states.
            # Newer release + this-platform file + one other-platform file
            # (QML binds re-evaluate on NOTIFY). ──
            controller._update_available = True
            controller._update_latest_version = "v0.2.0"
            controller._update_release_url = "https://example.com/releases/v0.2.0"
            controller._update_asset_name = "VieNeuTTS-0.2.0-linux-x64.zip"
            controller._update_asset_url = "https://example.com/lin"
            controller._update_other_assets = [
                {"name": "VieNeuTTS-0.2.0-windows-x64.zip", "url": "https://example.com/win"}
            ]
            controller.updateAvailableChanged.emit()
            controller.updateInfoChanged.emit()
            app.processEvents()
            toggle = settings_tab.findChildren(QObject, "otherPlatformsToggle")[0]
            out["available"] = {
                "banner_visible": settings_tab.findChildren(
                    QObject, "updateBanner"
                )[0].property("visible"),
                "download_visible": settings_tab.findChildren(
                    QObject, "downloadUpdateButton"
                )[0].property("visible"),
                "release_visible": settings_tab.findChildren(
                    QObject, "viewReleaseButton"
                )[0].property("visible"),
                "error_hidden": not settings_tab.findChildren(
                    QObject, "updateErrorLabel"
                )[0].property("visible"),
                # Expander: hidden until toggled, then lists the other file.
                "toggle_visible": toggle.property("visible"),
            }
            click_item(toggle)
            app.processEvents()
            # Repeater delegates live in the VISUAL tree (findChildren on the
            # QObject tree misses them — same reason voicePickerRow uses ifind).
            items = ifind("otherPlatformAssetButton")
            out["available"]["other_count_after_expand"] = len(items)
            out["available"]["other_names"] = [i.property("text") for i in items]
            # Check button still wired through the banner state.
            click_item(settings_tab.findChildren(QObject, "checkUpdatesButton")[0])
            app.processEvents()
            out["available"]["check_calls"] = controller.check_updates_calls
            support_btn = settings_tab.findChildren(QObject, "supportKofiButton")[0]
            out["available"]["support_visible"] = support_btn.property("visible")
            out["available"]["support_url"] = support_btn.property("tooltipText")

            results["settings_update_states"] = out
            out = {"scenario": "settings_cuda_states"}
            bridge.setCurrentTab("settings")
            settings_tab = settings_section("engine")
            names = {o.objectName() for o in settings_tab.findChildren(QObject)}
            required = {
                "cudaRuntimeCard", "cudaRuntimeInstallButton",
                "cudaRuntimeCancelButton", "cudaRuntimeRetryButton",
                "cudaRuntimeRemoveButton", "cudaRuntimeDetectLocalButton",
            }
            card = settings_tab.findChildren(QObject, "cudaRuntimeCard")[0]
            install = settings_tab.findChildren(QObject, "cudaRuntimeInstallButton")[0]
            cancel = settings_tab.findChildren(QObject, "cudaRuntimeCancelButton")[0]
            retry = settings_tab.findChildren(QObject, "cudaRuntimeRetryButton")[0]
            remove = settings_tab.findChildren(QObject, "cudaRuntimeRemoveButton")[0]
            detect = settings_tab.findChildren(QObject, "cudaRuntimeDetectLocalButton")[0]
            progress = settings_tab.findChildren(QObject, "cudaRuntimeProgress")[0]
            storage = settings_tab.findChildren(QObject, "cudaRuntimeStorageLabel")[0]
            local_summary = settings_tab.findChildren(
                QObject, "cudaRuntimeLocalSummary"
            )[0]

            # ── state: idle (controller defaults) ──
            # The CUDA row sits collapsed under "Nâng cao" (v0.1.14 rule: no
            # state needs it yet); its header opens it.
            out["idle_collapsed"] = {
                "expanded": settings_disclosure("cudaRuntimeToggle")[1].property("expanded"),
                "install_hidden": not install.property("visible"),
                "value_text": card.property("valueText"),
            }
            settings_expand("cudaRuntimeToggle")
            out["idle"] = {
                "all_present": required <= names,
                "card_visible": card.property("visible"),
                "install_visible": install.property("visible"),
                "install_enabled": install.property("enabled"),
                "cancel_hidden": not cancel.property("visible"),
                "retry_hidden": not retry.property("visible"),
                "remove_hidden": not remove.property("visible"),
                "local_summary": local_summary.property("text"),
            }

            # ── state: unsupported platform (card swaps to the warning notice) ──
            controller._cuda_runtime_supported = False
            controller._cuda_runtime_state = "unavailable"
            controller._cuda_runtime_error = "unsupported platform"
            controller.cudaRuntimeSupportedChanged.emit()
            controller.cudaRuntimeStateChanged.emit()
            controller.cudaRuntimeErrorChanged.emit()
            app.processEvents()
            unsupported_notice = settings_tab.findChildren(
                QObject, "cudaRuntimeUnsupportedNotice"
            )[0]
            out["unsupported"] = {
                "card_visible": card.property("visible"),
                "install_hidden": not install.property("visible"),
                "cancel_hidden": not cancel.property("visible"),
                "retry_hidden": not retry.property("visible"),
                "remove_hidden": not remove.property("visible"),
                "error_visible": unsupported_notice.property("visible"),
                "error_text": settings_tab.findChildren(
                    QObject, "cudaRuntimeUnsupportedError"
                )[0].property("text"),
            }
            # Restore the supported baseline that the states below assume.
            controller._cuda_runtime_supported = True
            controller._cuda_runtime_state = "unavailable"
            controller._cuda_runtime_error = ""
            controller.cudaRuntimeSupportedChanged.emit()
            controller.cudaRuntimeStateChanged.emit()
            controller.cudaRuntimeErrorChanged.emit()
            app.processEvents()

            # ── state: NVIDIA driver unavailable → install disabled + guide ──
            # Both CUDA rows collapsed by hand first: an unusable driver is a
            # state that needs them, so both must auto-expand.
            settings_expand("cudaRuntimeToggle", False)
            settings_expand("cudaRuntimeDetailsToggle", False)
            controller._cuda_runtime_driver_checked = True
            controller._cuda_runtime_driver_ready = False
            controller.cudaRuntimeDriverChanged.emit()
            app.processEvents()
            notice = settings_tab.findChildren(QObject, "cudaRuntimeDriverNotice")[0]
            recheck = settings_tab.findChildren(
                QObject, "cudaRuntimeDriverRecheckButton"
            )[0]
            out["driver_unavailable"] = {
                "install_visible": install.property("visible"),
                "install_enabled": install.property("enabled"),
                "install_disabled_reason": install.property("disabledReason"),
                "notice_visible": notice.property("visible"),
                "guide_visible": settings_tab.findChildren(
                    QObject, "cudaRuntimeDriverGuide"
                )[0].property("visible"),
                "guide_download_visible": settings_tab.findChildren(
                    QObject, "cudaRuntimeDriverDownloadButton"
                )[0].property("visible"),
                "recheck_visible": recheck.property("visible"),
                "recheck_text": recheck.property("text"),
                "runtime_auto_expanded": settings_disclosure("cudaRuntimeToggle")[1].property(
                    "expanded"
                ),
                "details_auto_expanded": settings_disclosure("cudaRuntimeDetailsToggle")[
                    1
                ].property("expanded"),
            }
            # A manual collapse sticks while the same state persists (a
            # re-emit of an unchanged state must not reopen it).
            settings_expand("cudaRuntimeToggle", False)
            controller.cudaRuntimeDriverChanged.emit()
            app.processEvents()
            out["driver_unavailable"]["manual_collapse_sticks"] = not settings_disclosure(
                "cudaRuntimeToggle"
            )[1].property("expanded")
            settings_expand("cudaRuntimeToggle")
            recheck.click()
            app.processEvents()
            out["driver_unavailable"]["refresh_calls"] = controller.cuda_refresh_calls
            detect.click()
            app.processEvents()
            out["driver_unavailable"]["discover_calls"] = controller.cuda_discover_calls
            # Restore the driver baseline: install/retry are gated on
            # cudaRuntimeInstallAllowed, and the states below assume a usable
            # driver (their own install click must land).
            controller._cuda_runtime_driver_checked = True
            controller._cuda_runtime_driver_ready = True
            controller.cudaRuntimeDriverChanged.emit()
            app.processEvents()

            # ── state: downloading ──
            controller._cuda_runtime_state = "downloading"
            controller._cuda_runtime_progress = 0.5
            controller._cuda_runtime_installed_bytes = 512
            controller.cudaRuntimeStateChanged.emit()
            controller.cudaRuntimeProgressChanged.emit()
            controller.cudaRuntimeStorageChanged.emit()
            app.processEvents()
            out["downloading"] = {
                "cancel_visible": cancel.property("visible"),
                "progress_visible": progress.property("visible"),
                "progress_value": progress.property("value"),
                "storage_text": storage.property("text"),
            }
            cancel.click()
            app.processEvents()
            out["downloading"]["cancel_calls"] = controller.cuda_cancel_calls

            # ── state: ready ──
            controller._cuda_runtime_state = "ready"
            controller._cuda_runtime_progress = 1.0
            controller._cuda_runtime_installed_bytes = 1_024
            controller.cudaRuntimeStateChanged.emit()
            controller.cudaRuntimeProgressChanged.emit()
            controller.cudaRuntimeStorageChanged.emit()
            app.processEvents()
            out["ready"] = {
                "remove_visible": remove.property("visible"),
                "restart_visible": settings_tab.findChildren(
                    QObject, "cudaRuntimeRestartNotice"
                )[0].property("visible"),
            }
            remove.click()
            app.processEvents()
            out["ready"]["confirm_visible"] = settings_tab.findChildren(
                QObject, "cudaRuntimeRemoveDialog"
            )[0].property("visible")
            out["ready"]["remove_calls_before_confirm"] = controller.cuda_remove_calls
            settings_tab.findChildren(
                QObject, "cudaRuntimeRemoveConfirmButton"
            )[0].click()
            app.processEvents()
            out["ready"]["remove_calls"] = controller.cuda_remove_calls

            # ── state: failed (+ local runtime scan) ──
            controller._cuda_runtime_state = "failed"
            controller._cuda_runtime_error = "checksum mismatch"
            controller.cudaRuntimeStateChanged.emit()
            controller.cudaRuntimeErrorChanged.emit()
            app.processEvents()
            out["failed_and_local"] = {
                "retry_visible": retry.property("visible"),
                "error_text": settings_tab.findChildren(
                    QObject, "cudaRuntimeErrorLabel"
                )[0].property("text"),
            }
            retry.click()
            app.processEvents()
            out["failed_and_local"]["install_calls_after_retry"] = (
                controller.cuda_install_calls
            )

            controller._local_cuda_runtimes = [
                {"label": "CUDA 12.8", "compatible": True, "reason": "compatible"},
                {"label": "CUDA 11.8", "compatible": False, "reason": "wrong version"},
            ]
            controller.localCudaRuntimesChanged.emit()
            app.processEvents()
            out["failed_and_local"]["local_summary"] = local_summary.property("text")
            # The driver-unavailable state already clicked detect: count only
            # this state's own call.
            detect_before = controller.cuda_discover_calls
            detect.click()
            app.processEvents()
            out["failed_and_local"]["discover_calls"] = (
                controller.cuda_discover_calls - detect_before
            )

            results["settings_cuda_states"] = out
            out = {"scenario": "settings_engine_affecting_writes"}
            bridge.setCurrentTab("settings")
            settings_tab = settings_section("engine")
            backend_combo = settings_tab.findChildren(QObject, "backendCombo")[0]
            precision_combo = settings_tab.findChildren(QObject, "precisionCombo")[0]
            field = settings_tab.findChildren(QObject, "modelRepoField")[0]

            # ── combo write seam: backend (no engine), then precision (live) ──
            out["engine"] = {}
            # The backend is an AppSegmented (Tự động/CPU/GPU NVIDIA): its
            # activated(value) signal is the user-action seam.
            backend_combo.activated.emit("torch")
            app.processEvents()
            out["engine"]["backend_after"] = controller.backend

            # With a running engine, an engine-affecting write retires it on
            # the spot — the change applies live, no restart banner exists.
            controller.engine_initialized = True
            activate_item(precision_combo, 1)  # fp32
            app.processEvents()
            out["engine"]["precision_after"] = controller.precision
            out["engine"]["engine_retired_with_engine"] = (
                controller.engine_initialized is False
            )

            # ── field editingFinished seam: empty field = official default ──
            out["model_repo"] = {
                "initial_text": field.property("text"),
                "placeholder": field.property("placeholderText"),
            }

            field.setProperty("text", "someone/vieneu-tts-custom")
            QMetaObject.invokeMethod(field, "editingFinished")
            app.processEvents()
            out["model_repo"]["repo_after_commit"] = controller.modelRepo

            # Same retire-on-change contract from the field seam.
            controller.engine_initialized = True
            field.setProperty("text", "other-team/vieneu-tts-v4")
            QMetaObject.invokeMethod(field, "editingFinished")
            app.processEvents()
            out["model_repo"]["repo_after_second_commit"] = controller.modelRepo
            out["model_repo"]["engine_retired_with_engine"] = (
                controller.engine_initialized is False
            )

            # Blank commit resets to the official default.
            field.setProperty("text", "   ")
            QMetaObject.invokeMethod(field, "editingFinished")
            app.processEvents()
            out["model_repo"]["repo_after_blank"] = controller.modelRepo

            results["settings_engine_affecting_writes"] = out
        elif scenario == "settings_ui_group":
            # Second window for the plain-fake Settings surfaces from the theme
            # switch onward (theme/language/output/delegates/profile card/section
            # nav/waveform): split from settings_group so the two halves are
            # parallel pytest items instead of one ~13 s driver scenario.
            bridge.setCurrentTab("settings")
            settings_tab = settings_section("general")
            out = {"scenario": "settings_theme"}
            # Color mode is an AppSegmented (FR-1.6): the root keeps the
            # tested `themeCombo` name; segments are Repeater delegates named
            # themeCombo_<value> (visual-tree lookup only).
            from PySide6.QtGui import QAccessible, QKeyEvent

            app.processEvents()
            theme_seg = settings_tab.findChildren(QQuickItem, "themeCombo")[0]
            segments = {v: ifind("themeCombo_" + v)[0] for v in ("system", "light", "dark")}
            out["pref_before"] = bridge.themePreference
            out["current_before"] = theme_seg.property("currentValue")
            out["index_before"] = theme_seg.property("currentIndex")

            def accessible(item):
                iface = QAccessible.queryAccessibleInterface(item)
                if iface is None:
                    return None
                return [iface.text(QAccessible.Text.Name), iface.role().name]

            out["segments"] = {
                v: {
                    "text": seg.property("text"),
                    "accessible": accessible(seg),
                    "height": round(seg.height()),
                    "width": round(seg.width()),
                }
                for v, seg in segments.items()
            }
            # User click → bridge preference, controller mirror, live theme.
            click_item(segments["light"])
            app.processEvents()
            out["bridge_pref_after"] = bridge.themePreference
            out["controller_theme_after"] = controller.theme
            out["effective_after"] = bridge.effectiveTheme
            out["current_after_click"] = theme_seg.property("currentValue")

            def key(item, code):
                QCoreApplication.sendEvent(
                    item, QKeyEvent(QEvent.Type.KeyPress, code, Qt.KeyboardModifier.NoModifier)
                )
                app.processEvents()

            # Arrow keys move the selection AND activate (write through).
            key(segments["light"], Qt.Key.Key_Right)
            out["pref_after_right"] = bridge.themePreference
            out["controller_after_right"] = controller.theme
            out["focus_after_right"] = bool(segments["dark"].hasActiveFocus())
            key(segments["dark"], Qt.Key.Key_Right)  # wraps to the first
            out["pref_after_wrap"] = bridge.themePreference
            key(segments["system"], Qt.Key.Key_Left)  # wraps back to the last
            key(segments["dark"], Qt.Key.Key_Left)
            out["pref_after_left"] = bridge.themePreference
            out["controller_after_left"] = controller.theme
            # Programmatic write: the strict binding still follows the bridge
            # and `activated` does NOT fire (controller mirror untouched).
            bridge.themePreference = "dark"
            app.processEvents()
            out["current_after_programmatic"] = theme_seg.property("currentValue")
            out["controller_after_programmatic"] = controller.theme
            bridge.themePreference = "light"  # leave the group in its old end state
            app.processEvents()

            results["settings_theme"] = out
            out = {"scenario": "settings_language"}
            bridge.setCurrentTab("settings")
            settings_tab = settings_section("general")
            lang_combo = settings_tab.findChildren(QObject, "languageCombo")[0]

            def tab_texts():
                return [o.property("text") for o in settings_tab.findChildren(QObject)]

            out["banner_absent"] = (
                len(settings_tab.findChildren(QObject, "languageRestartBanner")) == 0
            )
            out["language_before"] = controller.language
            activate_item(lang_combo, 2)  # en
            app.processEvents()
            out["language_after"] = controller.language
            # LIVE switch: this very tab and the nav re-render in English with
            # no restart ("Color mode" = SettingsTab's color-mode label).
            out["live_english_label"] = "Color mode" in tab_texts()
            out["nav_after"] = bridge.tabs[0]["label"]
            activate_item(lang_combo, 1)  # vi
            app.processEvents()
            out["language_back"] = controller.language
            out["live_vietnamese_label"] = "Chế độ màu sắc" in tab_texts()
            out["nav_back"] = bridge.tabs[0]["label"]

            results["settings_language"] = out
            out = {"scenario": "settings_output"}
            bridge.setCurrentTab("settings")
            settings_tab = settings_section("export")
            label = settings_tab.findChildren(QObject, "outputDirLabel")[0]
            reset = settings_tab.findChildren(QObject, "outputDirResetButton")[0]
            out["label_before"] = label.property("text")
            invoked = QMetaObject.invokeMethod(
                settings_tab, "setOutputDir", Q_ARG("QVariant", str(tmp / "exports"))
            )
            app.processEvents()
            out["invoked"] = invoked
            out["output_dir_after"] = controller.outputDir
            out["label_after"] = label.property("text")
            out["reset_visible"] = reset.property("visible")
            QMetaObject.invokeMethod(reset, "click")
            app.processEvents()
            out["output_dir_after_reset"] = controller.outputDir

            results["settings_output"] = out
            out = {"scenario": "settings_control_delegates"}
            bridge.setCurrentTab("settings")
            settings_tab = settings_section("voice")

            # ── temperature / speed / silence-p spin delegates ──
            spin = settings_tab.findChildren(QObject, "temperatureSpin")[0]
            out["temp_before"] = controller.temperature
            spin.setProperty("value", 120)  # ×100 → 1.20
            app.processEvents()
            out["temp_after"] = controller.temperature
            # SpinBox display text (the `text` property is write-only from C++).
            out["spin_text"] = spin.property("displayText")

            speed_spin = settings_tab.findChildren(QObject, "speedSpin")[0]
            out["speed_before"] = controller.speed
            speed_spin.setProperty("value", 150)
            app.processEvents()
            out["speed_after"] = controller.speed

            silence_spin = settings_tab.findChildren(QObject, "silencePSpin")[0]
            out["silence_p_before"] = controller.silenceP
            silence_spin.setProperty("value", 35)
            app.processEvents()
            out["silence_p_after"] = controller.silenceP

            # ── default voice: a read-only row linking to Giọng đọc (FR-3.6) ──
            out["default_picker_gone"] = not settings_tab.findChildren(
                QObject, "defaultVoiceCombo")
            out["default_value"] = settings_tab.findChildren(
                QObject, "settingsDefaultVoiceValue")[0].property("text")
            bridge.setVoicesView("clone")  # a clone view left open earlier
            click_item(settings_tab.findChildren(QObject, "settingsDefaultVoiceLink")[0])
            app.processEvents()
            out["default_link"] = [bridge.currentTab, bridge.voicesView]
            out["default_unchanged"] = controller.defaultVoice
            bridge.setCurrentTab("settings")
            app.processEvents()

            results["settings_control_delegates"] = out
            out = {"scenario": "settings_engine_profiles"}
            bridge.setCurrentTab("settings")
            settings_tab = settings_section("engine")
            names = {o.objectName() for o in settings_tab.findChildren(QObject)}
            required = {
                "engineProfileCard", "engineProfilePicker", "engineProfileCombo",
                "engineProfileReadinessBadge", "engineProfileDeviceLabel",
                "engineProfileStatusLabel", "languagePicker", "languagePickerCombo",
                "languagePickerNote",
            }
            badge = settings_tab.findChildren(QObject, "engineProfileReadinessText")[0]
            device = settings_tab.findChildren(QObject, "engineProfileDeviceLabel")[0]
            status = settings_tab.findChildren(QObject, "engineProfileStatusLabel")[0]
            combo = settings_tab.findChildren(QObject, "engineProfileCombo")[0]
            language = settings_tab.findChildren(QObject, "languagePickerCombo")[0]
            note = settings_tab.findChildren(QObject, "languagePickerNote")[0]

            def badge_text():
                return badge.property("text")

            def language_labels():
                return [row["label"] for row in qjs_to_py(language.property("model"))]

            # ── state: VieNeu ready (both axes) ──
            out["ready"] = {
                "all_present": required <= names,
                "combo_count": combo.property("count"),
                "combo_index": combo.property("currentIndex"),
                "badge_text": badge_text(),
                "device_text": device.property("text"),
                "status_text": status.property("text"),
                "language_count": language.property("count"),
                "language_index": language.property("currentIndex"),
                "language_labels": language_labels(),
                "language_visible": language.property("visible"),
                "language_note": note.property("text"),
            }

            # ── switch to a Qwen profile: the combo emits `activated` ──
            activate_item(combo, 1)
            app.processEvents()
            out["switch"] = {"calls": list(controller.switch_profile_calls)}
            # The real controller republishes the catalog for the new profile;
            # the fake mirrors that by flipping its own language list.
            controller._engine_profile = "qwen_custom_0_6b"
            controller._engine_profile_label = "Qwen3-TTS CustomVoice 0.6B"
            controller._synthesis_language = "auto"
            controller._profile_languages = [
                {"code": "auto", "label": "Auto", "modelName": "", "isAuto": True},
                {
                    "code": "zh",
                    "label": "中文",
                    "modelName": "Qwen3-TTS-12Hz-0.6B-CustomVoice",
                    "isAuto": False,
                },
                {
                    "code": "ja",
                    "label": "日本語",
                    "modelName": "Qwen3-TTS-12Hz-0.6B-CustomVoice",
                    "isAuto": False,
                },
            ]
            controller.engineProfileChanged.emit()
            controller.engineProfilesChanged.emit()
            controller.profileCatalogChanged.emit()
            controller.synthesisLanguageChanged.emit()
            app.processEvents()
            out["switch"]["combo_index"] = combo.property("currentIndex")
            out["switch"]["language_count"] = language.property("count")
            out["switch"]["language_labels"] = language_labels()
            out["switch"]["language_index"] = language.property("currentIndex")
            out["switch"]["language_visible"] = language.property("visible")
            out["switch"]["auto_note"] = note.property("text")

            # ── language choice reaches the controller ──
            activate_item(language, 1)
            app.processEvents()
            out["switch"]["language_calls"] = list(controller.set_language_calls)

            # ── state: model missing (installs belong to Settings) ──
            controller._profile_model_state = "unavailable"
            controller.profileModelChanged.emit()
            controller.profileReadyChanged.emit()
            app.processEvents()
            out["missing"] = {
                "badge_text": badge_text(),
                "status_text": status.property("text"),
            }

            # ── state: failed (the profile's own reason is shown) ──
            controller._profile_model_state = "failed"
            controller._profile_model_error = "install metadata is corrupt"
            controller.profileModelChanged.emit()
            controller.profileReadyChanged.emit()
            app.processEvents()
            out["failed"] = {
                "badge_text": badge_text(),
                "status_text": status.property("text"),
            }

            # ── state: the RUNTIME axis failing (a load that could not import
            # the promoted closure). The sentence must be the host's own reason
            # — the one that names the missing module — not the model error and
            # not the generic fallback. ──
            controller._profile_model_state = "ready"
            controller._profile_model_error = ""
            controller._profile_runtime_state = "failed"
            controller._profile_runtime_error = (
                "the managed Qwen runtime is incomplete: Python module 'sox' is missing."
            )
            controller.profileModelChanged.emit()
            controller.profileRuntimeChanged.emit()
            controller.profileReadyChanged.emit()
            app.processEvents()
            out["runtime_failed"] = {
                "badge_text": badge_text(),
                "status_text": status.property("text"),
            }
            controller._profile_runtime_state = "ready"
            controller._profile_runtime_error = ""
            controller.profileRuntimeChanged.emit()
            app.processEvents()

            # ── state: unsupported runtime on this host ──
            controller._profile_model_state = "unavailable"
            controller._profile_model_error = ""
            controller._profile_runtime_state = "unsupported"
            controller.profileModelChanged.emit()
            controller.profileRuntimeChanged.emit()
            controller.profileReadyChanged.emit()
            app.processEvents()
            out["unsupported"] = {
                "badge_text": badge_text(),
                "status_text": status.property("text"),
            }

            # ── state: a job is running (switching is refused) ──
            controller._profile_runtime_state = "ready"
            controller._busy = True
            controller.profileRuntimeChanged.emit()
            controller.busyChanged.emit()
            app.processEvents()
            out["busy"] = {"combo_enabled": combo.property("enabled")}

            results["settings_engine_profiles"] = out
            out = {"scenario": "settings_sections"}
            controller._busy = False
            controller.busyChanged.emit()
            app.processEvents()
            bridge.setCurrentTab("settings")
            settings_tab = settings_section("general")

            # Order-independence: this scenario defines the VieNeu default as
            # its baseline, whatever earlier scenarios left behind.
            controller.switchEngineProfile("vieneu")
            settings_tab.findChildren(QObject, "backendCombo")[0].activated.emit("auto")
            settings_tab.findChildren(QObject, "precisionCombo")[0].activated.emit(0)  # int8
            app.processEvents()

            # ── sub-navigation (FR-4.2): six sections, one shown at a time ──
            section_ids = ["general", "voice", "export", "engine", "models", "updates"]
            nav = settings_tab.findChildren(QObject, "settingsSectionNav")
            buttons = {sid: ifind("settingsNavButton_" + sid) for sid in section_ids}
            out["nav_present"] = len(nav) == 1
            out["nav_button_count"] = sum(len(v) for v in buttons.values())
            out["nav_labels"] = [buttons[sid][0].property("text") for sid in section_ids]
            out["nav_current_default"] = nav[0].property("currentSection") if nav else None

            def visible_sections():
                app.processEvents()
                return [
                    sid for sid in section_ids
                    if settings_tab.findChildren(QObject, "settingsSection_" + sid)[0].property(
                        "visible"
                    )
                ]

            def checked_buttons():
                return [sid for sid in section_ids if buttons[sid][0].property("checked")]

            out["selection"] = {}
            for sid in section_ids:
                click_item(buttons[sid][0])
                app.processEvents()
                out["selection"][sid] = {
                    "visible": visible_sections(),
                    "checked": checked_buttons(),
                    "current": settings_tab.property("currentSection"),
                }

            # ── one scroller: the sub-nav and the sections never put a
            # flickable inside the page scroll ──
            scrollers = set()

            def nested_flickables():
                nested = []
                for it in item_walk(settings_tab.property("contentItem")):
                    if not it.inherits("QQuickFlickable") or not it.isVisible():
                        continue
                    scrollers.add(it.objectName() or it.parentItem().objectName())
                    cur = it.parentItem()
                    while cur is not None and cur is not settings_tab:
                        if cur.inherits("QQuickFlickable"):
                            nested.append([it.objectName(), cur.objectName()])
                            break
                        cur = cur.parentItem()
                return nested

            out["nested"] = {}
            for sid in section_ids:
                settings_section(sid)
                if sid == "engine":
                    for name in ("precisionDisclosureToggle", "cudaRuntimeToggle",
                                 "cudaRuntimeDetailsToggle"):
                        settings_expand(name)
                out["nested"][sid] = nested_flickables()
            out["scrollers"] = sorted(scrollers)
            for name in ("precisionDisclosureToggle", "cudaRuntimeToggle",
                         "cudaRuntimeDetailsToggle"):
                settings_expand(name, False)

            # ── the filter narrows rows by label, across sections ──
            settings_section("export")
            field = settings_tab.findChildren(QObject, "settingsFilterField")[0]
            probes = [
                "themeCombo", "languageCombo", "livePreviewToggle",
                "settingsDefaultVoiceLink", "temperatureSpin", "speedSpin",
                "silencePSpin", "outputDirLabel", "exportFormatCombo",
                "m4bBitrateCombo",
                "engineSummaryCard", "engineProfileCard", "cudaRuntimeCard",
                "settingsModelSourceCard", "settingsUpdatesCard",
                "settingsSupportCard", "settingsFilterEmpty",
            ]

            def filtered(text):
                field.setProperty("text", text)
                app.processEvents()
                return {
                    "sections": visible_sections(),
                    "visible": [
                        n for n in probes
                        if settings_tab.findChildren(QObject, n)[0].property("visible")
                    ],
                    "checked": checked_buttons(),
                }

            m4b_combo = settings_tab.findChildren(QObject, "m4bBitrateCombo")[0]
            out["m4b_bitrate_initial_index"] = int(m4b_combo.property("currentIndex"))
            m4b_combo.activated.emit(2)
            app.processEvents()
            out["m4b_bitrate_after_pick"] = controller.m4bBitrate
            controller.m4bBitrate = "96k"
            app.processEvents()

            out["filter"] = {
                "speed": filtered("tốc độ"),
                "speed_ascii": filtered("toc do"),
                "m4b": filtered("m4b"),
                "cuda": filtered("CUDA"),
                "default_voice": filtered("giọng mặc định"),
                "updates": filtered("cap nhat"),
                "kofi": filtered("ko-fi"),
                "support": filtered("ung ho"),
                "none": filtered("zzzz"),
            }
            click_item(settings_tab.findChildren(QObject, "settingsFilterClearButton")[0])
            app.processEvents()
            out["filter"]["cleared"] = {
                "text": field.property("text"),
                "sections": visible_sections(),
                "empty_visible": settings_tab.findChildren(
                    QObject, "settingsFilterEmpty"
                )[0].property("visible"),
            }
            # jumpToSection (Main.qml's update link) selects AND clears a filter.
            field.setProperty("text", "CUDA")
            app.processEvents()
            QMetaObject.invokeMethod(settings_tab, "jumpToSection", Q_ARG("QVariant", "updates"))
            app.processEvents()
            out["filter"]["jump"] = {
                "text": field.property("text"),
                "sections": visible_sections(),
            }
            # Main.qml's in-app links: openUpdates() (the status-bar update
            # link) is openSettingsSection("updates"); Subtitles opens "models".
            field.setProperty("text", "CUDA")
            settings_tab.setProperty("currentSection", "general")
            app.processEvents()
            QMetaObject.invokeMethod(window, "openUpdates")
            settle()
            open_links = [settings_tab.property("currentSection"), field.property("text")]
            QMetaObject.invokeMethod(window, "openSettingsSection", Q_ARG("QVariant", "models"))
            settle()
            open_links.append(settings_tab.property("currentSection"))
            out["filter"]["open_links"] = open_links

            # ── Engine summary card: state, backend/precision, reason ──
            settings_section("engine")

            def text_of(name):
                return settings_tab.findChildren(QObject, name)[0].property("text")

            def visible_of(name):
                return settings_tab.findChildren(QObject, name)[0].property("visible")

            backend_seg = settings_tab.findChildren(QObject, "backendCombo")[0]
            out["summary"] = {
                "state": text_of("engineSummaryState"),
                "status_bar_state": find("statusModelState").property("text"),
                "backend": text_of("engineSummaryBackend"),
                "reason": text_of("detectedEngineLabel"),
                "reason_visible": visible_of("detectedEngineLabel"),
                "qwen_reason_visible": visible_of("engineSummaryReason"),
                "segmented_value": backend_seg.property("currentValue"),
                "segments": [
                    ifind("backendCombo_" + v)[0].property("text")
                    for v in ("auto", "onnx", "torch")
                ],
            }

            def family_states():
                # Effective visibility needs the owning section selected.
                states = {}
                settings_section("engine")
                for name in ("settingsBackendCard", "cudaRuntimeCard", "qwenDeviceCard",
                             "precisionDisclosureToggle"):
                    states[name] = visible_of(name)
                settings_section("models")
                for name in ("settingsModelSourceCard", "settingsQwenModelsCard",
                             "qwenRuntimeCard", "qwenModelCard"):
                    states[name] = visible_of(name)
                return states

            # ── switching profile flips the family-specific blocks both ways ──
            out["vieneu"] = family_states()
            controller.switchEngineProfile("qwen_custom_0_6b")
            app.processEvents()
            out["qwen"] = family_states()
            settings_section("engine")
            out["qwen_summary"] = {
                "backend": text_of("engineSummaryBackend"),
                "reason_visible": visible_of("engineSummaryReason"),
                "reason": text_of("engineSummaryReason"),
                "note_hidden": not visible_of("detectedEngineLabel"),
            }
            controller.switchEngineProfile("vieneu")
            app.processEvents()
            out["vieneu_again"] = family_states()

            # ── FR-7.1: Whisper API group + LLM advanced disclosure in Mô hình ──
            settings_section("models")
            preserved_llm_names = (
                "llmBaseUrlField",
                "llmModelField",
                "llmApiKeyField",
                "llmTestConnectionButton",
            )
            whisper_api_names = (
                "asrApiBaseUrlField",
                "asrApiModelField",
                "asrApiKeyField",
            )
            llm_advanced_names = (
                "llmModelRefineField",
                "llmModelTranslateField",
                "llmModelFitField",
                "llmConcurrencyField",
                "llmTimeoutField",
                "llmBatchSizeField",
            )
            models_present = {o.objectName() for o in settings_tab.findChildren(QObject)}
            adv_collapsed_before = not settings_disclosure("llmAdvancedToggle")[1].property(
                "expanded"
            )
            adv_hidden_before = [
                not settings_tab.findChildren(QObject, n)[0].isVisible()
                for n in llm_advanced_names
            ]
            settings_expand("llmAdvancedToggle", True)
            adv_visible_after = [
                bool(settings_tab.findChildren(QObject, n)[0].isVisible())
                for n in llm_advanced_names
            ]
            asr_key_field = settings_tab.findChildren(QObject, "asrApiKeyField")[0]
            llm_key_field = settings_tab.findChildren(QObject, "llmApiKeyField")[0]
            asr_model_field = settings_tab.findChildren(QObject, "asrApiModelField")[0]

            for fname, fval in (
                ("asrApiBaseUrlField", "https://asr.example.com/v1"),
                ("asrApiModelField", "whisper-large-v3-turbo"),
                ("asrApiKeyField", "sk-asr-secret"),
                ("llmModelRefineField", "gpt-4.1-mini"),
                ("llmModelTranslateField", "deepseek-chat"),
                ("llmModelFitField", "qwen2.5:14b"),
            ):
                fld = settings_tab.findChildren(QObject, fname)[0]
                fld.setProperty("text", fval)
                QMetaObject.invokeMethod(fld, "editingFinished")
            for nname, nval in (
                ("llmConcurrencyField", 4),
                ("llmTimeoutField", 180),
                ("llmBatchSizeField", 15),
            ):
                nfld = settings_tab.findChildren(QObject, nname)[0]
                nfld.setProperty("value", nval)
                QMetaObject.invokeMethod(nfld, "valueModified")
            app.processEvents()
            settings_expand("llmAdvancedToggle", False)
            out["ai_provider_settings"] = {
                "preserved_present": set(preserved_llm_names) <= models_present,
                "whisper_present": set(whisper_api_names) <= models_present,
                "advanced_present": (
                    {"llmAdvancedToggle"} | set(llm_advanced_names)
                ) <= models_present,
                "asr_key_password_echo": (
                    bool(asr_key_field.property("passwordEcho"))
                    and str(asr_key_field.property("displayText")) != "sk-asr-secret"
                    and len(str(asr_key_field.property("displayText"))) == len("sk-asr-secret")
                ),
                "asr_model_placeholder": str(asr_model_field.property("placeholderText")),
                "collapsed_before": adv_collapsed_before,
                "hidden_before": all(adv_hidden_before),
                "visible_after_expand": all(adv_visible_after),
                "writes": {
                    "asrApiBaseUrl": controller.asrApiBaseUrl,
                    "asrApiModel": controller.asrApiModel,
                    "asrApiKey": controller.asrApiKey,
                    "llmModelRefine": controller.llmModelRefine,
                    "llmModelTranslate": controller.llmModelTranslate,
                    "llmModelFit": controller.llmModelFit,
                    "llmConcurrency": controller.llmConcurrency,
                    "llmTimeoutS": controller.llmTimeoutS,
                    "llmBatchSize": controller.llmBatchSize,
                },
            }

            # ── FR-7.1/FR-7.3 (Task 8.1): runtime + optional-model rows ──
            def mobj(name):
                found = settings_tab.findChildren(QObject, name)
                return found[0] if found else None

            def mvisible(name):
                obj = mobj(name)
                return bool(obj is not None and obj.isVisible())

            def mtext(name):
                return str(mobj(name).property("text"))

            def combo_rows(name):
                return [
                    (str(row["value"]), str(row["label"]))
                    for row in qjs_to_py(mobj(name).property("model"))
                ]

            row_names = (
                "settingsFfmpegRuntimeRow",
                "settingsWhisperVadRow",
                "settingsSileroVadRow",
                "settingsSpeakerEmbeddingRow",
                "asrCloudFallbackToggle",
            )
            dub = {"rows_visible": {n: mvisible(n) for n in row_names}}
            # The backend combo mirrors asrBackends (and its note) live.
            backends = [[v for v, _ in combo_rows("asrBackendCombo")]]
            controller._asr_backends = ["auto", "faster_whisper", "whisper_cpp", "openai_api"]
            controller._asr_backend_note = "faster-whisper vắng mặt"
            controller.aiSettingsChanged.emit()
            app.processEvents()
            backends.append([v for v, _ in combo_rows("asrBackendCombo")])
            dub["backends"] = backends
            dub["backend_note"] = mtext("asrBackendDescription")
            controller._asr_backends = ["auto", "whisper_cpp", "openai_api"]
            controller._asr_backend_note = ""
            controller.aiSettingsChanged.emit()
            app.processEvents()
            # Recommended + default badges sit on the large-v3-turbo entry.
            model_labels = dict(combo_rows("asrModelField"))
            dub["badges"] = {
                "turbo": [b in model_labels["large-v3-turbo"] for b in ("Khuyên dùng", "Mặc định")],
                "base": [b in model_labels["base"] for b in ("Khuyên dùng", "Mặc định")],
                "current": str(mobj("asrModelField").property("currentText"))
                == model_labels["large-v3-turbo"],
            }
            dub["auto_help"] = mtext("asrApiBaseUrlDescription")
            # cuda12.4/cuda13.3 builds offer the "cuda" diarization device.
            dub["diar_devices"] = [v for v, _ in combo_rows("diarizationDeviceCombo")]
            toggle = mobj("asrCloudFallbackToggle")
            fallback = [bool(toggle.property("checked"))]
            click_item(toggle)
            app.processEvents()
            fallback += [controller.asrCloudFallback, bool(toggle.property("checked"))]
            dub["cloud_fallback"] = fallback
            dub["cloud_toggle_label"] = str(toggle.property("text"))
            # No whisper-cli and no published pack (macOS today): the Homebrew
            # guidance shows up front, install is off, and a re-check runs.
            runtime_btn = mobj("downloadWhisperCppRuntimeButton")
            whisper_guidance = [mvisible("asrRuntimeGuidanceLabel")]
            controller._whisper_cpp_runtime_note = "brew install whisper-cpp"
            controller.aiSettingsChanged.emit()
            app.processEvents()
            whisper_guidance += [
                mtext("asrRuntimeGuidanceLabel") if mvisible("asrRuntimeGuidanceLabel") else "",
                bool(runtime_btn.property("enabled")),
                str(runtime_btn.property("disabledReason")),
            ]
            click_item(mobj("asrRuntimeRefreshButton"))
            controller._whisper_cpp_runtime_note = ""
            controller.aiSettingsChanged.emit()
            app.processEvents()
            whisper_guidance += [
                mvisible("asrRuntimeGuidanceLabel"),
                bool(runtime_btn.property("enabled")),
                controller.asr_refresh_calls,
            ]
            dub["whisper_guidance"] = whisper_guidance

            # ffmpeg: system copy found → status names it; licence link shown.
            ffmpeg_states = {}

            def ffmpeg_state():
                install = mobj("settingsFfmpegInstallButton")
                return {
                    "status": mtext("settingsFfmpegStatusLabel"),
                    "install_enabled": bool(install.property("enabled")),
                    "install_reason": str(install.property("disabledReason")),
                    "remove_visible": mvisible("settingsFfmpegRemoveButton"),
                    "guidance": mtext("settingsFfmpegGuidanceLabel")
                    if mvisible("settingsFfmpegGuidanceLabel") else "",
                }

            ffmpeg_states["system"] = ffmpeg_state()
            dub["ffmpeg_license"] = (
                mvisible("settingsFfmpegLicenseLink"),
                "GPL-3.0-or-later" in mtext("settingsFfmpegLicenseLink"),
            )
            # Missing on an unpublished cell: install guidance, install off.
            controller.set_ffmpeg_status(available=False, ffmpeg="", ffprobe="")
            app.processEvents()
            ffmpeg_states["unpublished"] = ffmpeg_state()
            click_item(mobj("settingsFfmpegRefreshButton"))
            # Missing on a published cell: install runs.
            controller.set_ffmpeg_status(downloadable=True, note="")
            app.processEvents()
            ffmpeg_states["published"] = ffmpeg_state()
            click_item(mobj("settingsFfmpegInstallButton"))
            controller._ffmpeg_busy = True
            controller.ffmpegRuntimeChanged.emit()
            app.processEvents()
            ffmpeg_states["busy"] = {
                "install_enabled": bool(mobj("settingsFfmpegInstallButton").property("enabled")),
                "progress_visible": mvisible("settingsFfmpegProgressBar"),
            }
            controller._ffmpeg_busy = False
            controller._ffmpeg_message = "Đã cài đặt ffmpeg 7.1."
            controller.set_ffmpeg_status(
                available=True, managed=True, ffmpeg="/data/ffmpeg/bin/ffmpeg",
                ffprobe="/data/ffmpeg/bin/ffprobe",
            )
            app.processEvents()
            ffmpeg_states["managed"] = ffmpeg_state()
            ffmpeg_states["managed"]["message"] = mtext("settingsFfmpegMessageLabel")
            click_item(mobj("settingsFfmpegRemoveButton"))
            app.processEvents()
            dub["ffmpeg"] = ffmpeg_states
            dub["ffmpeg_calls"] = list(controller.ffmpeg_calls)

            # Optional audio models: download / remove by catalog id.
            def model_buttons():
                return {
                    prefix: (
                        bool(mobj(prefix + "Download").property("enabled")),
                        mvisible(prefix + "Remove"),
                    )
                    for prefix in (
                        "settingsWhisperVadRow",
                        "settingsSileroVadRow",
                        "settingsSpeakerEmbeddingRow",
                    )
                }

            dub["model_buttons_idle"] = model_buttons()
            click_item(mobj("settingsWhisperVadRowDownload"))
            click_item(mobj("settingsSileroVadRowRemove"))
            click_item(mobj("settingsSpeakerEmbeddingRowDownload"))
            app.processEvents()
            dub["model_calls"] = list(controller.audio_model_calls)
            dub["speaker_description"] = mtext("settingsSpeakerEmbeddingRowDescription")
            controller._audio_model_busy_id = "speaker-embedding"
            controller._audio_model_status = "Đang tải CAM++…"
            controller.audioModelsChanged.emit()
            app.processEvents()
            dub["model_buttons_busy"] = model_buttons()
            dub["model_busy_status"] = (
                mtext("settingsAudioModelStatusLabel"),
                mvisible("settingsAudioModelProgressBar"),
            )
            controller._audio_model_busy_id = ""
            controller._audio_model_status = ""
            controller.audioModelsChanged.emit()
            app.processEvents()
            out["ai_dubbing_rows"] = dub

            results["settings_sections"] = out
            out = {"scenario": "waveform_repaint"}
            # Paint discipline (perf 6.2): every waveform instance counts its
            # canvas paints in `paintCount`. Create is the current page, so the
            # Studio instance is hidden by the StackLayout; the create page's
            # ONE dock (FR-3.2) is itself hidden in subtitles mode, which is
            # how the hidden-instance legs below hide it.
            bridge.setCreateMode("compose")
            bridge.setCurrentTab("create")
            app.processEvents()
            studio_tab = find("studioTab")
            waves = {
                "text": tfind("playbackWaveform"),
                "studio": studio_tab.findChildren(QObject, "studioWaveform")[0],
            }
            meters = {"text": tfind("waveformIndicator")}

            def paints(items):
                return {k: int(v.property("paintCount")) for k, v in items.items()}

            def delta(before, items):
                now = paints(items)
                return {k: now[k] - before[k] for k in now}

            def quiesce(items, quiet_checks=3, timeout_ms=4000):
                # Wait until no instance has painted for a few consecutive
                # 50 ms pumps (trailing repaints of an earlier change must not
                # be counted as the next phase's paints).
                last, stable, waited = paints(items), 0, 0
                while stable < quiet_checks and waited < timeout_ms:
                    wait_ms(50)
                    waited += 50
                    now = paints(items)
                    stable = stable + 1 if now == last else 0
                    last = now

            # Live stream: a hidden meter neither animates nor paints …
            bridge.setCurrentTab("subtitles")
            controller.playbackState = "generating"
            controller.streamActive = True
            app.processEvents()
            quiesce(meters)
            before = paints(meters)
            for i in range(6):
                controller.streamLevel = 0.2 + 0.05 * i
                wait_ms(50)
            out["meter_paints_hidden"] = delta(before, meters)["text"]
            # … and the visible one does.
            bridge.setCreateMode("compose")
            bridge.setCurrentTab("create")
            app.processEvents()
            before = paints(meters)
            for i in range(6):
                controller.streamLevel = 0.2 + 0.05 * i
                wait_ms(50)
            # Poll (bounded) until the visible meter has painted instead of
            # sleeping a fixed tail; the hidden one is read over the same window.
            wait_for(lambda: delta(before, meters)["text"] > 0, timeout_ms=3000)
            out["meter_paints_during_stream"] = delta(before, meters)
            controller.streamActive = False
            controller.playbackState = "idle"

            controller.hasArtifact = True
            controller.waveformEnvelope = [0.2, 0.6, 1.0, 0.4] * 16
            controller.replayDurationMs = 12_000
            wait_for(lambda: int(waves["text"].property("paintCount")) > 0, timeout_ms=3000)
            out["visible_after_envelope"] = bool(waves["text"].property("visible"))
            out["painted_for_envelope"] = int(waves["text"].property("paintCount")) > 0

            # Replay: ticks move the playhead only — no canvas repaints.
            quiesce(waves)
            before = paints(waves)
            controller.replayActive = True
            for i in range(1, 13):
                controller.replayPosition = i / 24
                wait_ms(50)
            playhead = waves["text"].findChildren(QObject, "playhead")[0]
            canvas = waves["text"].findChildren(QObject, "waveformCanvas")[0]
            # Let the glide settle: poll for the playhead to arrive instead of a
            # fixed 1.2 s sleep (one timer tick per 50 ms pump).
            wait_for(
                lambda: abs(
                    float(playhead.property("x"))
                    - (float(canvas.property("x")) + 0.5 * float(canvas.property("width")))
                ) <= 1.0,
                timeout_ms=4000,
                pump=50,
            )
            out["paints_during_replay"] = delta(before, waves)
            out["playhead_visible"] = bool(playhead.property("visible"))
            out["playhead_x"] = float(playhead.property("x"))
            out["playhead_expected_x"] = float(canvas.property("x")) + 0.5 * float(
                canvas.property("width")
            )

            # Theme flip repaints the visible instance; hidden ones wait.
            before = paints(waves)
            flipped = "light" if bridge.effectiveTheme == "dark" else "dark"
            bridge.themePreference = flipped
            wait_for(lambda: delta(before, waves)["text"] >= 1, timeout_ms=3000)
            out["paints_after_theme"] = delta(before, waves)

            # A hidden instance waits, then catches up once it is shown: the
            # create tab hides when switching to subtitles, an envelope change
            # lands there, and switching back to create repaints.
            bridge.setCurrentTab("subtitles")
            app.processEvents()
            quiesce(waves)
            before = paints(waves)
            controller.waveformEnvelope = [0.3] * 64
            wait_ms(250)
            out["paints_while_hidden"] = delta(before, waves)["text"]
            bridge.setCreateMode("compose")
            bridge.setCurrentTab("create")
            wait_for(lambda: delta(before, waves)["text"] >= 1, timeout_ms=3000)
            out["hidden_paints_on_show"] = delta(before, waves)["text"]

            # Envelope and size changes repaint the visible instance.
            before = paints(waves)
            controller.waveformEnvelope = [0.5] * 64
            wait_for(lambda: delta(before, waves)["text"] >= 1, timeout_ms=3000)
            out["paints_after_envelope"] = delta(before, waves)["text"]
            before = paints(waves)
            window.setWidth(int(window.width()) + 120)
            wait_for(lambda: delta(before, waves)["text"] >= 1, timeout_ms=3000)
            out["paints_after_resize"] = delta(before, waves)["text"]
            controller.replayActive = False
            controller.hasArtifact = False
            app.processEvents()

            results["waveform_repaint"] = out
            out = {"scenario": "settings_combo_delegates"}
            # Popup delegate contract: opening a combo instantiates its delegates
            # and highlights currentIndex. A delegate that declares
            # `required property var modelData` but reads bare `index` throws
            # ReferenceError (required properties disable implicit index
            # injection) and the `highlighted` binding silently dies.
            bridge.setCurrentTab("settings")
            # The backend is a segmented control now; precision is the Engine
            # section's combo (inside its "Nâng cao" row, opened first).
            settings_tab = settings_section("engine")
            settings_expand("precisionDisclosureToggle")

            captured = []

            def record_message(_mode, _context, message):
                captured.append(str(message))

            qInstallMessageHandler(record_message)

            # Popups only open on a visible window and the harness never shows
            # the main one — show it (offscreen) before driving clicks.
            settings_tab.window().show()
            wait_for(lambda: settings_tab.window().isVisible())

            def hit_items(root, scene_point):
                # Deepest child chain under a scene point: what the window's
                # hit test would resolve for a click there (diagnostics).
                chain, item = [], root
                local = root.mapFromScene(scene_point)
                while item is not None:
                    chain.append(item)
                    child = item.childAt(local.x(), local.y())
                    if child is None:
                        break
                    item = child
                    local = item.mapFromScene(scene_point)
                return chain

            def combo_delegates():
                # In the popup's own window or overlay — walk EVERY window's visual tree.
                found = []
                for w in app.allWindows():
                    for obj in w.findChildren(QObject):
                        if obj.metaObject().className().startswith("ItemDelegate"):
                            if getattr(obj, "isVisible", lambda: True)():
                                found.append(obj)
                        elif hasattr(obj, "childItems"):
                            for item in obj.childItems():
                                if (
                                    item.metaObject().className().startswith("ItemDelegate")
                                    and item.isVisible()
                                    and item not in found
                                ):
                                    found.append(item)
                return found
            def click_at(point):
                for evt_type in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease):
                    ev = QMouseEvent(
                        evt_type, point, point, point,
                        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                        Qt.KeyboardModifier.NoModifier,
                    )
                    QCoreApplication.sendEvent(settings_tab.window(), ev)
                    app.processEvents()

            def open_combo(combo):
                if not QMetaObject.invokeMethod(combo, "openPopup"):
                    center = combo.mapToScene(
                        QPointF(combo.width() / 2, combo.height() / 2)
                    )
                    click_at(center)

            def close_combo(combo):
                if not QMetaObject.invokeMethod(combo, "closePopup"):
                    click_at(QPointF(40, 24))

            out["combo_results"] = {}
            out["opened"] = {}
            out["closed"] = {}
            settings_tab.window().requestActivate()
            wait_for(lambda: settings_tab.window().isActive())
            # All three combos share AppCombo.qml's delegate, so the
            # `index`-ReferenceError regression is pinned per delegate SOURCE:
            # one combo is enough to instantiate and highlight it.
            for name in ("precisionCombo",):
                combo = settings_tab.findChildren(QObject, name)[0]
                open_combo(combo)
                out.setdefault("hit", {})[name] = [
                    it.metaObject().className() + ":" + (it.objectName() or "")
                    for it in combo_delegates()
                ]
                # Popup incubation is asynchronous: a fixed sleep races it and
                # observes an empty popup — poll until every row materializes.
                out["opened"][name] = wait_for(
                    lambda: len(combo_delegates()) == combo.property("count")
                )
                during = combo_delegates()
                out["combo_results"][name] = {
                    "model_count": combo.property("count"),
                    "delegate_count": len(during),
                    "current_index": combo.property("currentIndex"),
                    "highlighted_index": combo.property("highlightedIndex"),
                    # Only this combo's popup is open, so during[] holds exactly
                    # its rows in model order.
                    "highlighted_delegate": [
                        d.property("highlighted") for d in during
                    ],
                }
                # Dismiss through the header (a press outside closes the popup;
                # re-clicking the combo would toggle) and poll for the popup's
                # delegates to be destroyed — otherwise they leak into the next
                # combo's observation.
                close_combo(combo)
                out["closed"][name] = wait_for(
                    lambda: not combo_delegates()
                )

            out["reference_errors"] = [
                m for m in captured if "is not defined" in m
            ]
            results["settings_combo_delegates"] = out

        elif scenario == "settings_qwen_states":
            bridge.setCurrentTab("settings")
            settings_tab = settings_section("models")
            # IA (Task 8.x): Qwen cards render only under a Qwen profile —
            # arm the fake first (a user switches the picker before installing).
            controller.switchEngineProfile("qwen_custom_0_6b")
            app.processEvents()
            # This pass reads the OFFICIAL install surface (PyTorch device
            # vocabulary, the wheel-matrix runtime cell), so select it
            # explicitly instead of riding the app's GGUF default.
            controller.setQwenVariant("official", "")
            app.processEvents()
            names = {o.objectName() for o in settings_tab.findChildren(QObject)}
            required = {
                "qwenDeviceCard", "qwenDeviceResolvedLabel", "qwenDeviceRefreshButton",
                "qwenDeviceUnsupportedLabel", "qwenRuntimeCard",
                "qwenRuntimeInstallButton", "qwenRuntimeCancelButton",
                "qwenRuntimeRepairButton", "qwenRuntimeRemoveButton",
                "qwenRuntimeImportButton", "qwenRuntimeStorageLabel",
                "qwenRuntimeProgress", "qwenRuntimeStatusLabel",
                "qwenRuntimeVariantLabel", "qwenRuntimeCpuNotice",
                "qwenModelCard", "qwenSharedStorageLabel",
                "qwenModelStoragePathLabel", "qwenModelOpenDirButton",
                "qwenModelCpuNotice",
            }
            install = settings_tab.findChildren(QObject, "qwenRuntimeInstallButton")[0]
            cancel = settings_tab.findChildren(QObject, "qwenRuntimeCancelButton")[0]
            repair = settings_tab.findChildren(QObject, "qwenRuntimeRepairButton")[0]
            remove = settings_tab.findChildren(QObject, "qwenRuntimeRemoveButton")[0]
            import_button = settings_tab.findChildren(QObject, "qwenRuntimeImportButton")[0]
            storage = settings_tab.findChildren(QObject, "qwenRuntimeStorageLabel")[0]
            progress = settings_tab.findChildren(QObject, "qwenRuntimeProgress")[0]
            status_label = settings_tab.findChildren(QObject, "qwenRuntimeStatusLabel")[0]
            variant_label = settings_tab.findChildren(QObject, "qwenRuntimeVariantLabel")[0]
            cpu_notice = settings_tab.findChildren(QObject, "qwenRuntimeCpuNotice")[0]
            model_cpu_notice = settings_tab.findChildren(QObject, "qwenModelCpuNotice")[0]
            shared = settings_tab.findChildren(QObject, "qwenSharedStorageLabel")[0]
            resolved = settings_tab.findChildren(QObject, "qwenDeviceResolvedLabel")[0]
            unsupported_reasons = settings_tab.findChildren(
                QObject, "qwenDeviceUnsupportedLabel"
            )[0]
            device_refresh = settings_tab.findChildren(QObject, "qwenDeviceRefreshButton")[0]
            open_model_dir = settings_tab.findChildren(QObject, "qwenModelOpenDirButton")[0]
            open_runtime_dir = settings_tab.findChildren(QObject, "qwenRuntimeOpenDirButton")[0]
            import_hint = settings_tab.findChildren(QObject, "qwenRuntimeImportHint")[0]

            # FR-4.2: the CPU guidance lives on the install cards (Mô hình);
            # the device chips under Engine › Nâng cao › Thiết bị cho Qwen.
            settings_section("models")
            cpu_guidance = {
                "cpu_guidance_visible": cpu_notice.property("visible"),
                "model_cpu_guidance_visible": model_cpu_notice.property("visible"),
            }
            settings_section("engine")
            settings_expand("qwenDeviceToggle")

            # ── device: chips carry support + reason (platform truth) ──
            chips = {i.objectName(): i for i in ifind("qwenDeviceChip_auto")
                     + ifind("qwenDeviceChip_cpu") + ifind("qwenDeviceChip_cuda")
                     + ifind("qwenDeviceChip_mps")}
            out["device"] = {
                "all_present": required <= names,
                "chip_count": len(chips),
                "auto_enabled": chips["qwenDeviceChip_auto"].property("enabled"),
                "cpu_enabled": chips["qwenDeviceChip_cpu"].property("enabled"),
                "cuda_enabled": chips["qwenDeviceChip_cuda"].property("enabled"),
                "cuda_reason": chips["qwenDeviceChip_cuda"].property("disabledReason"),
                "mps_enabled": chips["qwenDeviceChip_mps"].property("enabled"),
                "mps_reason": chips["qwenDeviceChip_mps"].property("disabledReason"),
                "resolved_text": resolved.property("text"),
                "unsupported_visible": unsupported_reasons.property("visible"),
                "unsupported_text": unsupported_reasons.property("text"),
                **cpu_guidance,
            }
            # A supported chip selects; a disabled one cannot (no slot hit). The
            # disabled chips are asserted above (enabled/reason) — clicking
            # them is not a thing the UI offers, so it is not simulated.
            click_item(chips["qwenDeviceChip_cpu"])
            app.processEvents()
            out["device"]["select_calls"] = list(controller.qwen_device_calls)
            click_item(device_refresh)
            app.processEvents()
            out["device"]["refresh_calls"] = controller.qwen_refresh_calls
            settings_section("models")

            # ── runtime: idle → downloading → ready → failed → unsupported ──
            out["runtime_idle"] = {
                "install_visible": install.property("visible"),
                "install_enabled": install.property("enabled"),
                "cancel_hidden": not cancel.property("visible"),
                "repair_hidden": not repair.property("visible"),
                "remove_hidden": not remove.property("visible"),
                "status_text": status_label.property("text"),
                "variant_text": variant_label.property("text"),
                "storage_text": storage.property("text"),
                "shared_text": shared.property("text"),
                "import_hint_visible": import_hint.property("visible"),
                "import_hint_text": import_hint.property("text"),
                "path_text": settings_tab.findChildren(
                    QObject, "qwenModelStoragePathLabel"
                )[0].property("text"),
            }
            install.click()
            app.processEvents()
            out["runtime_idle"]["install_calls"] = controller.qwen_install_calls
            # The runtime card's own folder shortcut (the model card's twin).
            click_item(open_runtime_dir)
            app.processEvents()
            out["runtime_open_dir_calls"] = list(controller.qwen_open_dir_calls)

            controller._qwen_runtime_state = "downloading"
            controller._qwen_runtime_progress = 0.42
            controller._qwen_runtime_installed_bytes = 512_000_000
            controller.qwenRuntimeStateChanged.emit()
            controller.qwenRuntimeProgressChanged.emit()
            controller.qwenRuntimeStorageChanged.emit()
            app.processEvents()
            out["runtime_downloading"] = {
                "cancel_visible": cancel.property("visible"),
                "progress_visible": progress.property("visible"),
                "progress_value": progress.property("value"),
                "storage_text": storage.property("text"),
                "install_hidden": not install.property("visible"),
            }
            cancel.click()
            app.processEvents()
            out["runtime_downloading"]["cancel_calls"] = controller.qwen_cancel_calls

            controller._qwen_runtime_state = "ready"
            controller._qwen_runtime_progress = 1.0
            controller._qwen_runtime_installed_bytes = 2_147_483_648
            controller.qwenRuntimeStateChanged.emit()
            controller.qwenRuntimeStorageChanged.emit()
            app.processEvents()
            verify = settings_tab.findChildren(QObject, "qwenVerifyFilesButton")[0]
            verify_result = settings_tab.findChildren(QObject, "qwenVerifyResultLabel")[0]
            out["runtime_ready"] = {
                "remove_visible": remove.property("visible"),
                "status_text": status_label.property("text"),
                "storage_text": storage.property("text"),
                "verify_visible": verify.property("visible"),
                "verify_result_hidden": not verify_result.property("visible"),
            }
            verify.click()
            app.processEvents()
            out["runtime_ready"]["verify_calls"] = controller.qwen_verify_calls
            out["runtime_ready"]["verify_result_text"] = verify_result.property("text")
            out["runtime_ready"]["verify_result_visible"] = verify_result.property("visible")
            remove.click()
            app.processEvents()
            out["runtime_ready"]["confirm_visible"] = settings_tab.findChildren(
                QObject, "qwenRuntimeRemoveDialog"
            )[0].property("visible")
            out["runtime_ready"]["remove_calls_before_confirm"] = controller.qwen_remove_calls
            settings_tab.findChildren(
                QObject, "qwenRuntimeRemoveConfirmButton"
            )[0].click()
            app.processEvents()
            out["runtime_ready"]["remove_calls"] = controller.qwen_remove_calls

            controller._qwen_runtime_state = "failed"
            controller._qwen_runtime_error = "install metadata is corrupt"
            controller.qwenRuntimeStateChanged.emit()
            controller.qwenRuntimeErrorChanged.emit()
            app.processEvents()
            out["runtime_failed"] = {
                "repair_visible": repair.property("visible"),
                "notice_visible": settings_tab.findChildren(
                    QObject, "qwenRuntimeFailureNotice"
                )[0].property("visible"),
                "error_text": settings_tab.findChildren(
                    QObject, "qwenRuntimeFailureErrorLabel"
                )[0].property("text"),
            }
            repair.click()
            app.processEvents()
            out["runtime_failed"]["repair_calls"] = controller.qwen_repair_calls

            # Unsupported host: no install affordance, reason visible instead.
            controller._qwen_runtime_supported = False
            controller._qwen_runtime_state = "unsupported"
            controller._qwen_runtime_error = "unsupported platform"
            controller.qwenRuntimeSupportChanged.emit()
            controller.qwenRuntimeStateChanged.emit()
            controller.qwenRuntimeErrorChanged.emit()
            app.processEvents()
            out["runtime_unsupported"] = {
                "install_hidden": not install.property("visible"),
                "notice_visible": settings_tab.findChildren(
                    QObject, "qwenRuntimeUnsupportedNotice"
                )[0].property("visible"),
                "error_text": settings_tab.findChildren(
                    QObject, "qwenRuntimeErrorLabel"
                )[0].property("text"),
                "cpu_guidance_hidden": not cpu_notice.property("visible"),
            }
            controller._qwen_runtime_supported = True
            controller._qwen_runtime_state = "unavailable"
            controller._qwen_runtime_error = ""
            controller.qwenRuntimeSupportChanged.emit()
            controller.qwenRuntimeStateChanged.emit()
            controller.qwenRuntimeErrorChanged.emit()
            app.processEvents()

            # ── models: per-row states + actions (visual-tree delegates) ──
            # The Repeater rebuilds its delegates whenever the row list
            # changes, so every read/click below looks the item up FRESH
            # (`ifind`) instead of caching one across a state change.
            def row_item(name, key):
                return ifind(name + "_" + key)[0]

            out["models_idle"] = {
                "row_count": len(ifind("qwenModelRow_customvoice") + ifind("qwenModelRow_base")),
                "label_text": row_item("qwenModelLabel", "base").property("text"),
                "state_text": row_item("qwenModelStateLabel", "base").property("text"),
                "install_visible": row_item("qwenModelInstallButton", "base").property("visible"),
                "repair_hidden": not row_item("qwenModelRepairButton", "base").property("visible"),
                "remove_hidden": not row_item("qwenModelRemoveButton", "base").property("visible"),
                "cancel_hidden": not row_item("qwenModelCancelButton", "base").property("visible"),
                "active_hidden": not row_item("qwenModelActiveBadge", "base").property("visible"),
                "storage_text": row_item("qwenModelStorageLabel", "base").property("text"),
            }
            click_item(row_item("qwenModelInstallButton", "base"))
            app.processEvents()
            out["models_idle"]["install_calls"] = list(controller.qwen_model_calls)

            # One row downloading: only that row shows progress + cancel, and
            # every row's actions are disabled while the shared lane is busy.
            # Task 6.3: QwenInstallCards binds controller.qwenModelsModel so
            # progress/installedBytes ticks update in place without rebuilding
            # delegates or tearing down the Cancel button mid-click.
            from shiboken6 import Shiboken

            for row in controller._qwen_models:
                if row["key"] == "base":
                    row["state"] = "downloading"
                    row["progress"] = 0.5
                    row["installedBytes"] = 1_250_000_000
                    row["busy"] = True
            controller.qwenModelsChanged.emit()
            app.processEvents()
            cancel_btn = row_item("qwenModelCancelButton", "base")
            cancel_ptr_before = Shiboken.getCppPointer(cancel_btn)[0]
            progress_before = float(row_item("qwenModelProgress", "base").property("value"))
            for frac, done_bytes in ((0.65, 1_600_000_000), (0.85, 2_100_000_000)):
                for row in controller._qwen_models:
                    if row["key"] == "base":
                        row["progress"] = frac
                        row["installedBytes"] = done_bytes
                controller.qwenModelsChanged.emit()
                app.processEvents()
            cancel_btn_after = row_item("qwenModelCancelButton", "base")
            cancel_ptr_after = Shiboken.getCppPointer(cancel_btn_after)[0]
            progress_after = float(row_item("qwenModelProgress", "base").property("value"))
            out["models_downloading"] = {
                "state_text": row_item("qwenModelStateLabel", "base").property("text"),
                "cancel_visible": cancel_btn_after.property("visible"),
                "progress_visible": row_item("qwenModelProgress", "base").property("visible"),
                "progress_before": progress_before,
                "progress_after": progress_after,
                "cancel_ptr_stable": cancel_ptr_before == cancel_ptr_after,
                "other_install_disabled": not row_item(
                    "qwenModelInstallButton", "customvoice"
                ).property("enabled"),
            }
            # Click the ORIGINAL cancel_btn reference from before the ticks.
            click_item(cancel_btn)
            app.processEvents()
            out["models_downloading"]["cancel_calls"] = list(controller.qwen_model_calls)

            for row in controller._qwen_models:
                row["state"] = "ready"
                row["ready"] = True
                row["busy"] = False
                row["progress"] = 1.0
                row["installedBytes"] = row["requiredBytes"]
                row["isActive"] = row["key"] == "base"
            controller.qwenModelsChanged.emit()
            app.processEvents()
            out["models_ready"] = {
                "state_text": row_item("qwenModelStateLabel", "base").property("text"),
                "remove_visible": row_item("qwenModelRemoveButton", "base").property("visible"),
                "active_visible": row_item("qwenModelActiveBadge", "base").property("visible"),
                "storage_text": row_item("qwenModelStorageLabel", "base").property("text"),
            }
            click_item(row_item("qwenModelRemoveButton", "base"))
            app.processEvents()
            out["models_ready"]["confirm_visible"] = settings_tab.findChildren(
                QObject, "qwenModelRemoveDialog"
            )[0].property("visible")
            # The call list accumulates the scenario's install/cancel hits, so
            # gate on the remove entry being absent until the confirm clicks.
            out["models_ready"]["removed_before_confirm"] = ["remove", "base"] in (
                controller.qwen_model_calls
            )
            click_item(settings_tab.findChildren(
                QObject, "qwenModelRemoveConfirmButton"
            )[0])
            app.processEvents()
            out["models_ready"]["remove_calls"] = list(controller.qwen_model_calls)

            for row in controller._qwen_models:
                if row["key"] == "base":
                    row["state"] = "failed"
                    row["ready"] = False
                    row["error"] = "install metadata is corrupt"
            controller.qwenModelsChanged.emit()
            app.processEvents()
            out["models_failed"] = {
                "state_text": row_item("qwenModelStateLabel", "base").property("text"),
                "repair_visible": row_item("qwenModelRepairButton", "base").property("visible"),
                "error_text": row_item("qwenModelErrorLabel", "base").property("text"),
            }
            click_item(row_item("qwenModelRepairButton", "base"))
            app.processEvents()
            out["models_failed"]["repair_calls"] = list(controller.qwen_model_calls)

            # ── offline import seams (dialogs stay closed headless) ──
            # The seams live on the extracted install-cards component (Task
            # 5.2) — the tab forwards nothing.
            pack = str(tmp / "qwen-pack")
            install_cards = settings_tab.findChildren(QObject, "qwenInstallCards")[0]
            QMetaObject.invokeMethod(
                install_cards, "pickQwenRuntimePack", Q_ARG("QVariant", pack)
            )
            QMetaObject.invokeMethod(
                install_cards, "pickQwenModelPack", Q_ARG("QVariant", "base"),
                Q_ARG("QVariant", pack)
            )
            app.processEvents()
            out["imports"] = list(controller.qwen_import_calls)
            # The import BUTTONS open native FolderDialogs, which stay closed
            # offscreen (same policy as the output-dir/import dialogs): the
            # tested contract is the QML seam above plus the enabled state.
            out["import_buttons_enabled"] = [
                row_item("qwenModelImportButton", "base").property("enabled"),
                import_button.property("enabled"),
            ]
            click_item(open_model_dir)
            app.processEvents()
            out["open_dir_calls"] = list(controller.qwen_open_dir_calls)
            out["asr_controls"] = {
                "language_combo": len(settings_tab.findChildren(QObject, "asrLanguageCombo")),
                "device_combo": len(settings_tab.findChildren(QObject, "asrDeviceCombo")),
                "threads_field": len(settings_tab.findChildren(QObject, "asrThreadsField")),
                "runtime_download_btn": len(
                    settings_tab.findChildren(QObject, "downloadWhisperCppRuntimeButton")
                ),
                "runtime_remove_btn": len(
                    settings_tab.findChildren(QObject, "removeWhisperCppRuntimeButton")
                ),
                "progress_bar": len(
                    settings_tab.findChildren(QObject, "asrDownloadProgressBar")
                ),
                "percent_label": len(
                    settings_tab.findChildren(QObject, "asrDownloadPercentLabel")
                ),
            }
        elif scenario == "settings_qwen_variants":
            # Task 5.2: the shared variant picker + the variant-aware install
            # cards. One pass covers the GGUF default a Qwen profile starts on,
            # the official format's cost notice, selection (format →
            # quantization → engine readout → device vocabulary), the GGUF model
            # matrix, busy gating, compact layout and the live locale switch.
            # FR-4.2: the picker + install cards live in Cài đặt › Mô hình.
            bridge.setCurrentTab("settings")
            settings_tab = settings_section("models")

            def vfind(name):
                return settings_tab.findChildren(QObject, name)[0]

            def vchip(name):
                items = ifind(name)
                return items[0] if items else None

            def vnotice():
                return vfind("qwenOfficialNotice")

            def vnotice_text():
                return ifind("qwenOfficialNoticeMessage")[0].property("text")

            # Under VieNeu there is no variant to pick — the control collapses
            # with the rest of the Qwen surface.
            out["vieneu_picker_hidden"] = not vfind("qwenVariantPicker").property("visible")

            controller.switchEngineProfile("qwen_custom_0_6b")
            app.processEvents()

            # Selected chips report `checked` (FR-1.5: `primary` is reserved
            # for a screen's one main action, never a picker selection).
            # The DEFAULT for the Qwen family: GGUF (the balanced format), so
            # the quantization row exists with Q8_0 armed, the readout names
            # the native engine, the device vocabulary is ggml's — and the
            # official cost notice is not shown (nothing to warn about).
            out["default"] = {
                "picker_visible": vfind("qwenVariantPicker").property("visible"),
                "gguf_active": vchip("qwenFormatChip_gguf").property("checked") is True,
                "official_active": vchip("qwenFormatChip_official").property("checked") is True,
                "quant_row_visible": vfind("qwenQuantizationRow").property("visible"),
                "q8_active": vchip("qwenQuantizationChip_Q8_0").property("checked") is True,
                "engine_text": vfind("qwenEngineReadout").property("text"),
                "device_label": vfind("engineProfileDeviceLabel").property("text"),
                "gguf_chip_text": vchip("qwenFormatChip_gguf").property("text"),
                "notice_visible": vnotice().property("visible"),
                "metal_present": vchip("qwenDeviceChip_metal") is not None,
                "mps_absent": vchip("qwenDeviceChip_mps") is None,
            }

            # → Official: the heavy path states its own cost (multi-GB runtime
            # + ~2.5 GB per profile, slower than GGUF), the quantization row
            # disappears and the PyTorch device vocabulary (mps, never metal)
            # swaps in.
            click_item(vchip("qwenFormatChip_official"))
            app.processEvents()
            out["variant_calls_official"] = list(controller.qwen_variant_calls)
            out["official"] = {
                "official_active": vchip("qwenFormatChip_official").property("checked") is True,
                "gguf_active": vchip("qwenFormatChip_gguf").property("checked") is True,
                "quant_row_visible": vfind("qwenQuantizationRow").property("visible"),
                "engine_text": vfind("qwenEngineReadout").property("text"),
                "device_label": vfind("engineProfileDeviceLabel").property("text"),
                "official_chip_text": vchip("qwenFormatChip_official").property("text"),
                "notice_visible": vnotice().property("visible"),
                "notice_title": vnotice().property("title"),
                "notice_text": vnotice_text(),
                "mps_present": vchip("qwenDeviceChip_mps") is not None,
                "metal_absent": vchip("qwenDeviceChip_metal") is None,
            }

            # → GGUF: the quantization row returns with Q8_0 armed (the
            # default), the engine readout flips to qwentts.cpp, the device
            # vocabulary swaps mps→metal, the official notice disappears and
            # the model card lists the whole variant matrix.
            click_item(vchip("qwenFormatChip_gguf"))
            app.processEvents()
            out["variant_calls_gguf"] = list(controller.qwen_variant_calls)
            out["gguf"] = {
                "quant_row_visible": vfind("qwenQuantizationRow").property("visible"),
                "q8_active": vchip("qwenQuantizationChip_Q8_0").property("checked") is True,
                "q4_active": vchip("qwenQuantizationChip_Q4_K_M").property("checked") is True,
                "engine_text": vfind("qwenEngineReadout").property("text"),
                "device_label": vfind("engineProfileDeviceLabel").property("text"),
                "notice_visible": vnotice().property("visible"),
                "mps_absent": vchip("qwenDeviceChip_mps") is None,
                "metal_present": vchip("qwenDeviceChip_metal") is not None,
                "runtime_variant": vfind("qwenRuntimeVariantLabel").property("text"),
                "shared_text": vfind("qwenSharedStorageLabel").property("text"),
                "path_text": vfind("qwenModelStoragePathLabel").property("text"),
                "import_hint": vfind("qwenRuntimeImportHint").property("text"),
                "row_keys": sorted(
                    i.objectName() for i in item_walk(window_items)
                    if i.objectName().startswith("qwenModelRow_")
                ),
                "selected_badges": sum(
                    1
                    for i in item_walk(window_items)
                    if i.objectName().startswith("qwenModelSelectedBadge_")
                    and i.property("visible")
                ),
            }

            # A quantization switch stays inside GGUF and re-arms the other
            # chip — never a format change.
            click_item(vchip("qwenQuantizationChip_Q4_K_M"))
            app.processEvents()
            out["variant_calls_q4"] = controller.qwen_variant_calls[-1]
            out["q4_active"] = vchip("qwenQuantizationChip_Q4_K_M").property("checked") is True

            # Row installs address their exact variant key — the selected
            # quantization never rewrites another row's identity.
            def vrow(name, key):
                return ifind(name + "_" + key)[0]

            click_item(vrow("qwenModelInstallButton", "base-Q4_K_M"))
            app.processEvents()
            out["variant_install_call"] = controller.qwen_model_calls[-1]

            # Busy gating: a running job disables every selection chip (the
            # controller refuses too — the control must not offer the call).
            controller.busy = True
            app.processEvents()
            out["busy_disabled"] = not vchip("qwenFormatChip_official").property(
                "enabled"
            ) and not vchip("qwenQuantizationChip_Q8_0").property("enabled")
            controller.busy = False
            app.processEvents()

            # Compact layout (640 px threshold): the Flow rows wrap instead of
            # clipping — the picker and its chips stay visible and usable.
            default_width = window.width()
            window.setWidth(560)
            app.processEvents()
            q4_chip = vchip("qwenQuantizationChip_Q4_K_M")
            q4_chip.forceActiveFocus(Qt.TabFocusReason)
            app.processEvents()
            out["compact"] = {
                "picker_visible": vfind("qwenVariantPicker").property("visible"),
                "q4_chip_enabled": q4_chip.property("enabled"),
                "chip_takes_focus": bool(q4_chip.property("activeFocus")),
                "engine_text": vfind("qwenEngineReadout").property("text"),
            }
            window.setWidth(default_width)
            app.processEvents()

            # Live locale switch: the English catalog renders the spec's
            # wording ("Official full weights" / compatible-engine readout) and
            # the new default/recommended + official-cost copy.
            lang_combo = settings_tab.findChildren(QObject, "languageCombo")[0]
            activate_item(lang_combo, 2)  # en
            app.processEvents()
            out["english"] = {
                "official_chip_text": vchip("qwenFormatChip_official").property("text"),
                "gguf_chip_text": vchip("qwenFormatChip_gguf").property("text"),
                "engine_text": vfind("qwenEngineReadout").property("text"),
                "quant_row_visible": vfind("qwenQuantizationRow").property("visible"),
                "notice_title": vnotice().property("title"),
                "notice_text": vnotice_text(),
                "notice_visible": vnotice().property("visible"),
            }
            activate_item(lang_combo, 1)  # vi
            app.processEvents()

            # Back to official: PyTorch readout returns, the quantization row
            # hides, the official two-row matrix and the mps vocabulary
            # restore — the GGUF device pref is untouched.
            click_item(vchip("qwenFormatChip_official"))
            app.processEvents()
            out["official_again"] = {
                "variant_calls": list(controller.qwen_variant_calls),
                "quant_row_visible": vfind("qwenQuantizationRow").property("visible"),
                "engine_text": vfind("qwenEngineReadout").property("text"),
                "device_label": vfind("engineProfileDeviceLabel").property("text"),
                "mps_present": vchip("qwenDeviceChip_mps") is not None,
                "metal_absent": vchip("qwenDeviceChip_metal") is None,
                "row_keys": sorted(
                    i.objectName() for i in item_walk(window_items)
                    if i.objectName().startswith("qwenModelRow_")
                ),
            }
        elif scenario == "settings_qwen_setup":
            bridge.setCurrentTab("settings")
            settings_tab = settings_section("engine")
            combo = settings_tab.findChildren(QObject, "engineProfileCombo")[0]
            dialog = (settings_tab.findChildren(QObject, "qwenSetupDialog") or [None])[0]

            def sfind(name):
                items = settings_tab.findChildren(QObject, name)
                return items[0] if items else None

            def sprop(name, prop):
                item = sfind(name)
                return item.property(prop) if item is not None else None

            def dialog_items():
                if dialog is None:
                    return []
                content = dialog.property("contentItem")
                return item_walk(content) if content is not None else []

            def setup_item(name):
                item = sfind(name)
                if item is not None:
                    return item
                for it in dialog_items():
                    if it.objectName() == name:
                        return it
                return None

            def dialog_open():
                return bool(dialog.property("visible")) if dialog is not None else False

            out["startup"] = {
                "dialog_present": dialog is not None,
                "dialog_open": dialog_open(),
                "continue_visible": sprop("qwenContinueSetupButton", "visible"),
            }

            if dialog is not None:
                controller._profile_model_state = "checking"
                controller._profile_runtime_state = "checking"
                controller.profileModelChanged.emit()
                controller.profileRuntimeChanged.emit()
                controller.profileReadyChanged.emit()
                app.processEvents()
                activate_item(combo, 1)
                app.processEvents()
                settle()
                out["checking"] = {
                    "dialog_open": dialog_open(),
                    "switch_calls": list(controller.switch_profile_calls),
                    "active_profile": controller.engineProfile,
                }

                for row in controller._qwen_models:
                    row["isActive"] = row["profile"] == "qwen_custom_0_6b"
                controller.qwenModelsChanged.emit()
                controller._profile_model_state = "unavailable"
                controller._profile_runtime_state = "unavailable"
                controller.profileModelChanged.emit()
                controller.profileRuntimeChanged.emit()
                controller.profileReadyChanged.emit()
                app.processEvents()
                settle()

                model_install = setup_item("qwenSetupModelInstallButton_customvoice-Q8_0")
                out["settled"] = {
                    "dialog_open": dialog_open(),
                    "active_profile": controller.engineProfile,
                    "setup_rows": sorted(
                        i.objectName() for i in dialog_items()
                        if i.objectName().startswith("qwenSetupModelRow_")
                    ),
                    "settings_rows": sorted(
                        i.objectName() for i in item_walk(window_items)
                        if i.objectName().startswith("qwenModelRow_")
                    ),
                    "model_subtitle": sprop("qwenSetupModelCard", "subtitle"),
                    "profile_text": sprop("qwenSetupProfileLabel", "text"),
                    "runtime_install_visible": sprop(
                        "qwenSetupRuntimeInstallButton", "visible"
                    ),
                    "model_install_visible": (
                        model_install.property("visible")
                        if model_install is not None
                        else None
                    ),
                    "finish_enabled": sprop("qwenSetupFinishButton", "enabled"),
                }
                runtime_install = setup_item("qwenSetupRuntimeInstallButton")
                if runtime_install is not None:
                    click_item(runtime_install)
                if model_install is not None:
                    click_item(model_install)
                app.processEvents()
                out["settled"]["runtime_install_calls"] = controller.qwen_install_calls
                out["settled"]["model_install_calls"] = list(controller.qwen_model_calls)

                close_button = setup_item("qwenSetupCloseButton")
                if close_button is not None:
                    click_item(close_button)
                app.processEvents()
                out["closed"] = {
                    "dialog_open": dialog_open(),
                    "active_profile": controller.engineProfile,
                    "continue_visible": sprop("qwenContinueSetupButton", "visible"),
                }

                continue_button = sfind("qwenContinueSetupButton")
                if continue_button is not None:
                    click_item(continue_button)
                app.processEvents()
                out["reopened"] = {"dialog_open": dialog_open()}

                controller._profile_model_state = "ready"
                controller._profile_runtime_state = "ready"
                controller.profileModelChanged.emit()
                controller.profileRuntimeChanged.emit()
                controller.profileReadyChanged.emit()
                app.processEvents()
                out["ready"] = {
                    "dialog_open": dialog_open(),
                    "finish_enabled": sprop("qwenSetupFinishButton", "enabled"),
                }
                finish_button = setup_item("qwenSetupFinishButton")
                if finish_button is not None:
                    click_item(finish_button)
                app.processEvents()
                out["finished"] = {
                    "dialog_open": dialog_open(),
                    "continue_visible": sprop("qwenContinueSetupButton", "visible"),
                }

                controller.switchEngineProfile("vieneu")
                app.processEvents()
                out["back_to_vieneu"] = {
                    "dialog_open": dialog_open(),
                    "continue_visible": sprop("qwenContinueSetupButton", "visible"),
                }
                activate_item(combo, 1)
                app.processEvents()
                settle()
                out["ready_reselect"] = {
                    "dialog_open": dialog_open(),
                    "active_profile": controller.engineProfile,
                    "continue_visible": sprop("qwenContinueSetupButton", "visible"),
                    "switch_calls": list(controller.switch_profile_calls),
                }
        elif scenario == "settings_qwen_setup_fallback":
            bridge.setCurrentTab("settings")
            app.processEvents()
            settings_tab = settings_section("engine")
            combo = settings_tab.findChildren(QObject, "engineProfileCombo")[0]
            dialog = next(
                (
                    c
                    for c in settings_tab.findChildren(QObject)
                    if c.objectName() == "qwenSetupDialog"
                ),
                None,
            )

            def dialog_open():
                return bool(dialog is not None and dialog.property("visible"))

            def sitem(name):
                return next(
                    (
                        c
                        for c in settings_tab.findChildren(QObject)
                        if c.objectName() == name
                    ),
                    None,
                )

            def sprop(name, prop):
                item = sitem(name)
                return item.property(prop) if item is not None else None

            controller._profile_model_state = "checking"
            controller._profile_runtime_state = "checking"
            controller.profileModelChanged.emit()
            controller.profileRuntimeChanged.emit()
            controller.profileReadyChanged.emit()

            for row in controller._qwen_models:
                row["isActive"] = row["profile"] == "qwen_custom_0_6b"
                row["isSelected"] = row["key"] == "customvoice-Q8_0"
                row["ready"] = row["key"] == "customvoice-Q4_K_M"
                row["state"] = "ready" if row["ready"] else "unavailable"
            controller.qwenModelsChanged.emit()
            app.processEvents()

            activate_item(combo, 1)
            app.processEvents()
            settle()

            controller._profile_model_state = "unavailable"
            controller._profile_runtime_state = "ready"
            controller.profileModelChanged.emit()
            controller.profileRuntimeChanged.emit()
            controller.profileReadyChanged.emit()
            app.processEvents()
            settle()

            out["custom"] = {
                "dialog_open": dialog_open(),
                "variant_calls": list(controller.qwen_variant_calls),
                "quantization": controller.qwenGgufQuantization,
            }

            for row in controller._qwen_models:
                row["isActive"] = row["profile"] == "qwen_custom_0_6b"
                row["isSelected"] = row["key"] == "customvoice-Q4_K_M"
                row["ready"] = row["key"] == "customvoice-Q4_K_M"
                row["state"] = "ready" if row["ready"] else "unavailable"
            controller.qwenModelsChanged.emit()
            controller._profile_model_state = "ready"
            controller._profile_runtime_state = "ready"
            controller.profileModelChanged.emit()
            controller.profileRuntimeChanged.emit()
            controller.profileReadyChanged.emit()
            app.processEvents()
            settle()
            out["custom_ready"] = {
                "dialog_open": dialog_open(),
                "continue_visible": sprop("qwenContinueSetupButton", "visible"),
            }

            controller.switchEngineProfile("vieneu")
            app.processEvents()
            controller.setQwenVariant("gguf", "Q8_0")
            controller.qwen_variant_calls.clear()
            for row in controller._qwen_models:
                row["isActive"] = False
                row["ready"] = row["key"] == "customvoice-Q4_K_M"
                row["state"] = "ready" if row["ready"] else "unavailable"
            controller.qwenModelsChanged.emit()
            controller._profile_model_state = "checking"
            controller._profile_runtime_state = "checking"
            controller.profileModelChanged.emit()
            controller.profileRuntimeChanged.emit()
            controller.profileReadyChanged.emit()
            app.processEvents()

            activate_item(combo, 2)
            app.processEvents()
            settle()

            for row in controller._qwen_models:
                row["isActive"] = row["profile"] == "qwen_base_0_6b"
            controller.qwenModelsChanged.emit()
            app.processEvents()

            controller._profile_model_state = "unavailable"
            controller._profile_runtime_state = "ready"
            controller.profileModelChanged.emit()
            controller.profileRuntimeChanged.emit()
            controller.profileReadyChanged.emit()
            app.processEvents()
            settle()

            out["base"] = {
                "dialog_open": dialog_open(),
                "variant_calls": list(controller.qwen_variant_calls),
                "quantization": controller.qwenGgufQuantization,
            }

            close_button = sitem("qwenSetupCloseButton")
            if close_button is not None:
                click_item(close_button)
            app.processEvents()
        elif scenario == "settings_qwen_setup_manual_open":
            bridge.setCurrentTab("settings")
            app.processEvents()
            settings_tab = settings_section("engine")
            combo = settings_tab.findChildren(QObject, "engineProfileCombo")[0]
            dialog = next(
                (
                    c
                    for c in settings_tab.findChildren(QObject)
                    if c.objectName() == "qwenSetupDialog"
                ),
                None,
            )

            def dialog_open():
                return bool(dialog is not None and dialog.property("visible"))

            def sitem(name):
                return next(
                    (
                        c
                        for c in settings_tab.findChildren(QObject)
                        if c.objectName() == name
                    ),
                    None,
                )

            def ditem(name):
                if dialog is None:
                    return None
                content = dialog.property("contentItem")
                for item in item_walk(content) if content is not None else []:
                    if item.objectName() == name:
                        return item
                return None

            controller._profile_model_state = "checking"
            controller._profile_runtime_state = "checking"
            controller.profileModelChanged.emit()
            controller.profileRuntimeChanged.emit()
            controller.profileReadyChanged.emit()
            app.processEvents()

            activate_item(combo, 1)
            app.processEvents()
            settle()

            continue_button = sitem("qwenContinueSetupButton")
            if continue_button is not None:
                click_item(continue_button)
            app.processEvents()
            settle()
            out["manual_open"] = {"dialog_open": dialog_open()}

            chip = ditem("qwenSetupQuantizationChip_Q4_K_M")
            if chip is not None:
                click_item(chip)
            app.processEvents()
            settle()
            out["chip"] = {"variant_calls": list(controller.qwen_variant_calls)}

            for row in controller._qwen_models:
                row["isActive"] = row["profile"] == "qwen_custom_0_6b"
                row["isSelected"] = row["key"] == "customvoice-Q4_K_M"
                row["ready"] = row["key"] == "customvoice-Q8_0"
                row["state"] = "ready" if row["ready"] else "unavailable"
            controller.qwenModelsChanged.emit()
            controller._profile_model_state = "unavailable"
            controller._profile_runtime_state = "ready"
            controller.profileModelChanged.emit()
            controller.profileRuntimeChanged.emit()
            controller.profileReadyChanged.emit()
            app.processEvents()
            settle()

            out["settled"] = {
                "dialog_open": dialog_open(),
                "quantization": controller.qwenGgufQuantization,
                "variant_calls": list(controller.qwen_variant_calls),
            }

            close_button = sitem("qwenSetupCloseButton")
            if close_button is not None:
                click_item(close_button)
            app.processEvents()
        elif scenario == "surface_profile_bindings":
            # Phase 6 Task 6.2: every synthesis surface offers only what the
            # ACTIVE profile can serve — the picker's catalog, whether a
            # language control exists at all, and whether the primary action
            # can start. One window drives every branch; the fake republishes
            # its catalogs the way the real controller does on a switch.
            bridge.setCreateMode("compose")
            bridge.setCurrentTab("create")
            editor = tfind("textEditor")
            editor.setProperty("text", "Xin chào thế giới")
            app.processEvents()

            picker = tfind("voicePicker")
            # The Text tab's language control is its OWN LanguagePicker
            # instance, reached through the named wrapper (the paragraph tab's
            # createLanguagePicker) so the objectName is pinned too.
            text_language = tfind("createLanguagePicker")
            language_combo = text_language.findChildren(QObject, "languagePickerCombo")[0]
            language_note = text_language.findChildren(QObject, "languagePickerNote")[0]
            generate = tfind("generateButton")
            # The inline emotion-tag toolbar is VieNeu-only: its visibility and
            # the reason sentence that replaces it are read through every
            # profile state below.
            emotion_toolbar = tfind("emotionToolbar")
            emotion_note = tfind("emotionNote")

            def flat_ids():
                return [row["id"] for row in qjs_to_py(picker.property("flatModel"))]

            def flat_labels():
                return [row["label"] for row in qjs_to_py(picker.property("flatModel"))]

            def trigger_text():
                # The picker's own trigger line: the chosen voice, or the
                # reason this profile has none to offer.
                return [i.property("text") for i in item_walk(picker)
                        if i.objectName() == "voicePickerTriggerLabel"][0]

            # ── VieNeu with no language chosen (the real startup state): its
            # engine takes no language argument, so the control is absent with
            # the reason instead of implying a choice that changes nothing. ──
            controller._synthesis_language = ""
            controller.synthesisLanguageChanged.emit()
            app.processEvents()
            out["vieneu_unset"] = {
                "flat_ids": flat_ids(),
                "selected_voice": picker.property("selectedVoice"),
                "effective_voice": picker.property("effectiveVoice"),
                "picker_enabled": picker.property("enabled"),
                "language_visible": language_combo.property("visible"),
                "language_note": language_note.property("text"),
                "generate_enabled": generate.property("enabled"),
                "generate_reason": generate.property("disabledReason"),
                "emotion_visible": emotion_toolbar.property("visible"),
                "emotion_note": emotion_note.property("text"),
            }

            # ── VieNeu with an explicit language: the control appears, with the
            # profile's own declared list (native names). ──
            controller._synthesis_language = "vi"
            controller.synthesisLanguageChanged.emit()
            app.processEvents()
            out["vieneu_chosen"] = {
                "language_visible": language_combo.property("visible"),
                "language_labels": [row["label"] for row in qjs_to_py(
                    language_combo.property("model"))],
                "language_index": language_combo.property("currentIndex"),
                "language_note": language_note.property("text"),
            }

            # ── switch to Qwen CustomVoice (installed + ready): the pinned
            # speakers replace the VieNeu catalog, the stale VieNeu selection is
            # dropped for the first speaker, and the language control appears
            # with the profile's own default. ──
            controller._engine_profile = "qwen_custom_0_6b"
            controller._engine_profile_label = "Qwen3-TTS CustomVoice 0.6B"
            controller._synthesis_language = "auto"
            controller._profile_languages = [
                {"code": "auto", "label": "Auto", "modelName": "Auto", "isAuto": True},
                {"code": "zh", "label": "中文", "modelName": "Chinese", "isAuto": False},
                {"code": "ja", "label": "日本語", "modelName": "Japanese", "isAuto": False},
            ]
            controller._profile_voices = [
                {"id": "Vivian", "label": "Vivian", "description": "",
                 "nativeLanguage": "Chinese", "languages": []},
                {"id": "Ryan", "label": "Ryan", "description": "",
                 "nativeLanguage": "English", "languages": []},
                {"id": "Sohee", "label": "Sohee", "description": "",
                 "nativeLanguage": "Korean", "languages": []},
            ]
            controller._profile_clones = []
            controller.engineProfileChanged.emit()
            controller.engineProfilesChanged.emit()
            controller.profileCatalogChanged.emit()
            controller.synthesisLanguageChanged.emit()
            app.processEvents()
            out["qwen_presets"] = {
                "flat_ids": flat_ids(),
                "flat_labels": flat_labels(),
                "selected_voice": picker.property("selectedVoice"),
                "effective_voice": picker.property("effectiveVoice"),
                "voice_info": qjs_to_py(picker.property("currentVoiceInfo")),
                "language_visible": language_combo.property("visible"),
                "language_labels": [row["label"] for row in qjs_to_py(
                    language_combo.property("model"))],
                "language_index": language_combo.property("currentIndex"),
                "language_note": language_note.property("text"),
                "generate_enabled": generate.property("enabled"),
                "generate_reason": generate.property("disabledReason"),
                "emotion_visible": emotion_toolbar.property("visible"),
                "emotion_note": emotion_note.property("text"),
            }

            # ── the same profile before its install lands: the primary action
            # is disabled WITH the install reason instead of failing on click. ──
            controller._profile_model_state = "unavailable"
            controller.profileModelChanged.emit()
            controller.profileReadyChanged.emit()
            app.processEvents()
            out["qwen_not_installed"] = {
                "generate_enabled": generate.property("enabled"),
                "generate_reason": generate.property("disabledReason"),
                "language_visible": language_combo.property("visible"),
            }
            controller._profile_model_state = "ready"
            controller.profileModelChanged.emit()
            controller.profileReadyChanged.emit()
            app.processEvents()

            # ── Qwen Base before its first enrollment: nothing to pick, so the
            # picker states why and the primary action is disabled for the same
            # reason. ──
            controller._engine_profile = "qwen_base_0_6b"
            controller._engine_profile_label = "Qwen3-TTS Base 0.6B"
            controller._profile_voices = []
            controller._profile_clones = []
            controller.engineProfileChanged.emit()
            # engineProfilesChanged carries the isActive flip the real
            # controller publishes with it (EngineState reads the table).
            controller.engineProfilesChanged.emit()
            controller.profileCatalogChanged.emit()
            app.processEvents()
            out["base_empty"] = {
                "flat_ids": flat_ids(),
                "picker_enabled": picker.property("enabled"),
                "selected_voice": picker.property("selectedVoice"),
                "trigger_text": trigger_text(),
                "generate_enabled": generate.property("enabled"),
                "generate_reason": generate.property("disabledReason"),
                "emotion_visible": emotion_toolbar.property("visible"),
                "emotion_note": emotion_note.property("text"),
            }

            # ── Base with an enrolled clone: the clone becomes the only
            # compatible voice, and the batch run is re-seeded with it (the
            # batch controller's own fallback is the VieNeu-scoped default). ──
            controller._profile_clones = [
                {"id": "clone_1", "label": "Giọng của tôi", "transcript": "xin chào"},
            ]
            controller.profileCatalogChanged.emit()
            app.processEvents()
            out["base_clone"] = {
                "flat_ids": flat_ids(),
                "flat_labels": flat_labels(),
                "selected_voice": picker.property("selectedVoice"),
                "effective_voice": picker.property("effectiveVoice"),
                "current_index": picker.property("currentIndex"),
                "picker_enabled": picker.property("enabled"),
                "generate_enabled": generate.property("enabled"),
                "batch_voice": fake_batch.renderVoice,
                "language_note": language_note.property("text"),
                "emotion_visible": emotion_toolbar.property("visible"),
                "emotion_note": emotion_note.property("text"),
            }

            # ── back to VieNeu: the clone is not offered any more, and the
            # selection returns to the profile's own default voice. ──
            controller._engine_profile = "vieneu"
            controller._engine_profile_label = "VieNeu-TTS v3 Turbo"
            controller._synthesis_language = "vi"
            controller._profile_languages = [
                {"code": "vi", "label": "Tiếng Việt", "modelName": "", "isAuto": False},
                {"code": "en", "label": "English", "modelName": "", "isAuto": False},
            ]
            controller._profile_voices = []
            controller._profile_clones = []
            controller.engineProfileChanged.emit()
            controller.engineProfilesChanged.emit()
            controller.profileCatalogChanged.emit()
            controller.synthesisLanguageChanged.emit()
            app.processEvents()
            out["back_to_vieneu"] = {
                "flat_ids": flat_ids(),
                "selected_voice": picker.property("selectedVoice"),
                "effective_voice": picker.property("effectiveVoice"),
                "batch_voice": fake_batch.renderVoice,
                "emotion_visible": emotion_toolbar.property("visible"),
                "emotion_note": emotion_note.property("text"),
            }

            # ── the other three surfaces bind the same capability seam: their
            # language controls exist and follow the profile (paragraph bar,
            # audiobook card, subtitle studio). `visible` reads the EFFECTIVE
            # value in Qt Quick, so every read happens while its own tab is
            # current — a hidden tab reports its whole subtree hidden. ──
            bridge.setCreateMode("document")
            bridge.setCurrentTab("create")
            app.processEvents()
            para_language = pfind("createLanguagePicker")
            # Scope INSIDE the bar's own picker: the paragraph tab also hosts
            # the subtitle studio's control, which uses the same inner names.
            para_combo = para_language.findChildren(QObject, "languagePickerCombo")[0]
            para_note = para_language.findChildren(QObject, "languagePickerNote")[0]
            para_visible = bool(para_combo.property("visible"))
            para_note_text = str(para_note.property("text"))
            subtitle_language = sfind("subtitleLanguagePicker")

            # The audiobook card (and every control inside it) stays hidden
            # until a book is loaded, so open the committed fixture through the
            # REAL controller: the card is then genuinely on screen and its
            # controls' visibility is a statement about the bindings rather
            # than about the card's own gate.
            bridge.setCurrentTab("audiobook")
            app.processEvents()
            audiobook_ctl = engine.rootContext().contextProperty("audiobook")
            fixtures = Path(vienetts_app.__file__).resolve().parents[2] / "tests" / "fixtures"
            audiobook_ctl.openEpub(str(fixtures / "sample.epub"))
            wait_for(lambda: audiobook_ctl.currentBookId != "", 10000)
            audiobook_tab = find("audiobookTab")
            audiobook_language = audiobook_tab.findChildren(
                QObject, "audiobookLanguagePicker")[0]
            audiobook_combo = audiobook_language.findChildren(
                QObject, "languagePickerCombo")[0]
            audiobook_note = audiobook_language.findChildren(
                QObject, "languagePickerNote")[0]
            render_all = audiobook_tab.findChildren(QObject, "renderAllButton")[0]
            out["other_surfaces"] = {
                "book_card_visible": bool(audiobook_tab.findChildren(
                    QObject, "audiobookBookCard")[0].property("visible")),
                "para_language_present": para_language is not None,
                "para_takes_language": para_language.property("takesLanguage"),
                "para_language_visible": para_visible,
                "para_note": para_note_text,
                "subtitle_language_present": subtitle_language is not None,
                "subtitle_takes_language": subtitle_language.property("takesLanguage"),
                "audiobook_language_present": audiobook_language is not None,
                "audiobook_takes_language": audiobook_language.property("takesLanguage"),
                "audiobook_language_visible": bool(audiobook_combo.property("visible")),
                "audiobook_note": str(audiobook_note.property("text")),
                # The audiobook's own voice selection rides the same picker
                # seam, so a render cannot be queued on a stale VieNeu voice.
                "audiobook_render_voice": audiobook_ctl.renderVoice,
                "audiobook_render_enabled": bool(render_all.property("enabled")),
            }
            # A Qwen profile turns the paragraph bar's control on (same seam),
            # and its un-installed state disables the audiobook's batch render
            # with the install reason.
            controller._engine_profile = "qwen_custom_0_6b"
            controller._engine_profile_label = "Qwen3-TTS CustomVoice 0.6B"
            controller._synthesis_language = "auto"
            controller._profile_languages = [
                {"code": "auto", "label": "Auto", "modelName": "Auto", "isAuto": True},
                {"code": "zh", "label": "中文", "modelName": "Chinese", "isAuto": False},
            ]
            controller._profile_model_state = "unavailable"
            controller.engineProfileChanged.emit()
            controller.engineProfilesChanged.emit()
            controller.profileCatalogChanged.emit()
            controller.profileModelChanged.emit()
            controller.profileReadyChanged.emit()
            controller.synthesisLanguageChanged.emit()
            bridge.setCreateMode("document")
            bridge.setCurrentTab("create")
            app.processEvents()
            out["other_surfaces"]["para_language_visible_qwen"] = bool(
                para_combo.property("visible"))
            out["other_surfaces"]["para_note_qwen"] = str(para_note.property("text"))
            bridge.setCurrentTab("audiobook")
            app.processEvents()
            out["other_surfaces"]["audiobook_render_enabled_blocked"] = bool(
                render_all.property("enabled"))
            out["other_surfaces"]["audiobook_render_reason"] = str(
                render_all.property("disabledReason"))

            # ── the Settings audio card's VieNeu-only controls: the app-wide
            # default voice and the temperature field belong to the VieNeu
            # profile. Under a Qwen profile they must read as unavailable with
            # the reason on screen. The default voice is a read-only row here
            # (FR-3.6): it is chosen in Giọng đọc, never written from Settings. ──
            controller._profile_voices = [
                {"id": "Vivian", "label": "Vivian", "nativeLanguage": "Chinese"},
                {"id": "Ryan", "label": "Ryan", "nativeLanguage": "English"},
            ]
            controller.profileCatalogChanged.emit()
            bridge.setCurrentTab("settings")
            app.processEvents()
            settings_tab = settings_section("voice")
            default_voice_value = settings_tab.findChildren(
                QObject, "settingsDefaultVoiceValue")[0]
            default_voice_link = settings_tab.findChildren(
                QObject, "settingsDefaultVoiceLink")[0]
            default_voice_note = settings_tab.findChildren(
                QObject, "defaultVoiceNote")[0]
            temperature_spin = settings_tab.findChildren(QObject, "temperatureSpin")[0]
            temperature_note = settings_tab.findChildren(QObject, "temperatureNote")[0]

            def settings_engine_state():
                return {
                    "default_value_visible": bool(default_voice_value.property("visible")),
                    "default_link_enabled": bool(default_voice_link.property("enabled")),
                    "default_note": str(default_voice_note.property("text")),
                    "default_voice": controller.defaultVoice,
                    "temperature_enabled": bool(temperature_spin.property("enabled")),
                    "temperature_note": str(temperature_note.property("text")),
                }

            out["settings_qwen"] = settings_engine_state()

            # Back on VieNeu both controls return, with no note.
            controller._engine_profile = "vieneu"
            controller._engine_profile_label = "VieNeu-TTS v3 Turbo"
            controller._profile_voices = []
            controller._profile_clones = []
            controller.engineProfileChanged.emit()
            controller.engineProfilesChanged.emit()
            controller.profileCatalogChanged.emit()
            app.processEvents()
            out["settings_vieneu"] = settings_engine_state()
        elif scenario == "stream_group":
            # Cancel mid-stream (FR-4.2): stops synthesis at a chunk boundary AND
            # the sink immediately, resets busy/streamActive silently with only
            # the "Đã hủy" toast, and no audio is retained.
            wv = tfind("waveformIndicator")
            session = {"seen_active": False}

            def _on_stream_changed():
                if controller.streamActive:
                    session["seen_active"] = True

            controller.streamActiveChanged.connect(_on_stream_changed)

            tfind("textEditor").setProperty("text", "Xin chào thế giới")
            app.processEvents()
            find("generateButton").click()
            # Wait until the worker ACTUALLY began generating before cancelling:
            # cancel() drains the queue, so cancelling before pickup would drop
            # the request silently and leave busy stuck True forever.
            wait_for(lambda: len(stream_sdk.infer_stream_calls) == 1)
            cancel_btn = find("cancelButton")
            out["cancel_visible_mid_stream"] = bool(cancel_btn.property("visible"))
            cancel_btn.click()
            settled = wait_for(lambda: not controller.busy and not controller.streamActive)
            app.processEvents()

            out["settled_after_cancel"] = settled
            out["saw_session_live"] = session["seen_active"]
            out["no_error_banner"] = controller.errorText == ""
            out["toast_visible"] = bool(find("toastLabel").property("visible"))
            out["toast_text"] = find("toastLabel").property("text")
            out["no_audio_retained"] = not controller.hasAudio
            out["waveform_hidden_after_cancel"] = not bool(wv.property("visible"))
            # Cancel hits BOTH paths (AC-2): synthesis never produced done-audio
            # AND the audio sink hard-stopped back to StoppedState.
            out["sink_state_after_cancel"] = (
                sink_holder["sink"].state() if "sink" in sink_holder else "?"
            )

            results["stream_cancel"] = out
            out = {"scenario": "stream_error_recover"}
            # Hide the cancel toast the same way error_flow does (its timer is
            # 2 s; the next phase asserts no toast shows after an ERROR).
            for _t in find('toastLabel').findChildren(QObject):
                if 'Timer' in _t.metaObject().className():
                    QMetaObject.invokeMethod(_t, 'stop')
                    find('toastLabel').setProperty('visible', False)
                    break
            app.processEvents()
            # Mid-stream SDK failure → generic error banner (NOT models-missing),
            # then an immediate successful generation fully recovers the UI state
            # on the SAME controller/shell: busy/streaming reset, error cleared,
            # fresh audio exportable.
            wv = tfind("waveformIndicator")
            err_label = find("errorLabel")
            toast = find("toastLabel")

            risings = {"n": 0, "level": None, "error": None}

            def _count_rising():
                # Sample the session-start state AT the rising edge: the
                # controller resets streamLevel before publishing the edge
                # and submits the job after it, so no chunk can have landed
                # yet. Read later (after wait_for pumps the loop), a loaded
                # machine has often delivered the first chunk already.
                if controller.streamActive:
                    risings["n"] += 1
                    risings["level"] = float(controller.streamLevel)
                    risings["error"] = controller.errorText

            controller.streamActiveChanged.connect(_count_rising)

            # ── Phase 1: exactly ONE mid-stream SDK failure ──
            stream_sdk.fail_next = True
            tfind("textEditor").setProperty("text", "Xin chào thế giới")
            app.processEvents()
            find("generateButton").click()
            settled = wait_for(lambda: not controller.busy and not controller.streamActive)
            app.processEvents()

            out["settled_after_error"] = settled
            err_text = str(err_label.property("text"))
            out["error_visible"] = bool(err_label.property("visible"))
            out["error_text"] = err_text
            # Generic failure ⇒ models-missing flag/overlay must stay absent.
            out["models_missing_absent"] = not controller.modelsMissing
            out["no_audio_from_failed_session"] = not controller.hasAudio
            # Error, not cancel: no toast; sink was hard-stopped by the reset.
            out["toast_absent"] = not bool(toast.property("visible"))
            out["sink_state_after_error"] = (
                sink_holder["sink"].state() if "sink" in sink_holder else "?"
            )
            out["waveform_hidden_after_error"] = not bool(wv.property("visible"))

            # ── Phase 2: successful recovery on the same controller/shell ──
            out["regenerate_enabled"] = bool(find("generateButton").property("enabled"))
            rising_before = risings["n"]
            risings["level"] = risings["error"] = None  # phase 2's edge only
            find("generateButton").click()
            started = wait_for(lambda: controller.streamActive)
            app.processEvents()
            out["recovered_stream_started"] = started
            out["recovered_level_reset"] = risings["level"] == 0.0
            out["error_cleared_at_start"] = (
                risings["error"] == "" and not bool(err_label.property("visible"))
            )
            out["recovery_started_fresh_session"] = risings["n"] > rising_before
            done = wait_for(
                lambda: controller.hasAudio and not controller.busy
                and not controller.streamActive
            )
            app.processEvents()

            out["recovery_completed"] = done
            out["recovered_busy_false"] = not controller.busy
            out["recovered_stream_inactive"] = not controller.streamActive
            out["recovered_waveform_hidden"] = not bool(wv.property("visible"))
            out["recovered_error_still_clear"] = controller.errorText == ""
            out["export_ok_after_recovery"] = controller.exportWav("")
            out["last_export_path"] = controller.lastExportPath

            results["stream_error_recover"] = out
            out = {"scenario": "para_import_oversize"}
            # FR-4.6b surface: a genuinely oversized .txt through the REAL
            # AppController.importDocument → errorText carries the IMPORT_CHAR_LIMIT
            # refusal → importPath echoes it → errorBanner shows it verbatim.
            bridge.setCreateMode("document")
            bridge.setCurrentTab("create")
            app.processEvents()
            big = tmp / "big.txt"
            # 19-char unit × 11k = 209k > IMPORT_CHAR_LIMIT (200k).
            content = "Xin chào thế giới. " * 11_000
            big.write_text(content, encoding="utf-8")

            invoked = QMetaObject.invokeMethod(
                paragraph_tab, "importPath", Q_ARG("QVariant", str(big))
            )
            app.processEvents()

            err_label = pfind("errorLabel")
            label_text = str(err_label.property("text"))
            out["invoked"] = bool(invoked)
            out["banner_visible"] = bool(pfind("errorBanner").property("visible"))
            out["label_visible"] = bool(err_label.property("visible"))
            out["error_text"] = label_text
            out["mentions_limit"] = "200,000" in label_text and "too large" in label_text
            out["matches_controller_error"] = label_text == str(controller.errorText)
            out["editor_empty"] = pfind("paragraphEditor").property("text") == ""
            results["para_import_oversize"] = out

        elif scenario == "stream_cross_tab":
            # TWO sessions through ONE real controller + shell: the Text tab
            # completes a full stream cycle, then the Paragraph/File tab of the
            # SAME instance streams — asserting per-tab session resets and that
            # tab 1's final peak level never leaks into tab 2's indicator.
            t_wv = tfind("waveformIndicator")
            p_wv = pfind("waveformIndicator")
            sessions = {
                "phase": 1,
                "live": [False, False],
                "wave": [False, False],
                "levels": [[], []],
                "levels_at_activation": [None, None],
                "indicator_levels_at_activation": [None, None],
            }

            def _on_cross_active():
                if not controller.streamActive:
                    return
                idx = sessions["phase"] - 1
                wv = t_wv if idx == 0 else p_wv
                sessions["levels_at_activation"][idx] = float(controller.streamLevel)
                sessions["indicator_levels_at_activation"][idx] = float(
                    wv.property("level")
                )
                sessions["live"][idx] = True
                if bool(wv.property("visible")):
                    sessions["wave"][idx] = True

            controller.streamActiveChanged.connect(_on_cross_active)
            controller.streamLevelChanged.connect(
                lambda: sessions["levels"][sessions["phase"] - 1].append(
                    float(controller.streamLevel)
                )
            )

            # ── Session 1: Text tab, full cycle ──
            tfind("textEditor").setProperty("text", "Xin chào thế giới")
            app.processEvents()
            find("generateButton").click()
            done1 = wait_for(
                lambda: controller.hasAudio and not controller.busy
                and not controller.streamActive
            )
            app.processEvents()

            out["s1_completed"] = done1
            out["s1_segments"] = len(stream_sdk.infer_stream_calls)
            out["s1_saw_live"] = sessions["live"][0]
            out["s1_wave_visible_during"] = sessions["wave"][0]
            out["s1_peak"] = max(sessions["levels"][0]) if sessions["levels"][0] else 0.0
            out["s1_inactive_after"] = not controller.streamActive
            out["s1_waveform_hidden_after"] = not bool(t_wv.property("visible"))
            out["s1_history_cleared"] = int(t_wv.property("historyCount")) == 0
            # Done-path stale-level SETUP evidence: nothing resets streamLevel at
            # done, so tab 1's indicator still binds its final peak...
            out["s1_level_retained_indicator"] = float(t_wv.property("level"))
            out["s1_level_retained_controller"] = float(controller.streamLevel)

            # ── Session 2: Paragraph tab, SAME controller/shell instance ──
            bridge.setCreateMode("document")
            bridge.setCurrentTab("create")  # visibility updates need current tab
            app.processEvents()
            sessions["phase"] = 2
            pfind("paragraphEditor").setProperty("text", "Đoạn thứ nhất. Đoạn thứ hai.")
            app.processEvents()
            out["p_generate_enabled"] = bool(pfind("generateButton").property("enabled"))
            s2_segments_before = len(stream_sdk.infer_stream_calls)
            pfind("generateButton").click()
            started2 = wait_for(lambda: controller.streamActive)
            app.processEvents()
            # Leak guard, read BEFORE any chunk can arrive (the fake delays them):
            # a fresh session resets streamLevel to 0 at start (FR-4.2), so THIS
            # tab's indicator must show 0/empty history — never tab 1's peak.
            out["s2_session_started"] = started2
            out["s2_level_at_activation"] = sessions["levels_at_activation"][1]
            out["s2_indicator_level_at_activation"] = sessions[
                "indicator_levels_at_activation"
            ][1]
            out["s2_level_reset_controller"] = out["s2_level_at_activation"] == 0.0
            out["s2_indicator_fresh_level"] = (
                out["s2_indicator_level_at_activation"] == 0.0
            )
            done2 = wait_for(lambda: controller.hasAudio and not controller.busy)
            app.processEvents()

            out["s2_completed"] = done2
            out["s2_has_audio"] = controller.hasAudio
            # ── moved from para_stream_e2e: the paragraph submit sent THIS tab's
            # document through the streaming seam (slice = tab 2's own calls) ──
            s2_calls = stream_sdk.infer_stream_calls[s2_segments_before:]
            out["s2_doc_text_sent"] = str(s2_calls[0]["text"]) if s2_calls else ""
            out["s2_segment_count"] = len(s2_calls)
            out["s2_saw_live"] = sessions["live"][1]
            out["s2_wave_visible_during"] = sessions["wave"][1]
            out["s2_peak"] = max(sessions["levels"][1]) if sessions["levels"][1] else 0.0
            # Drain window (rqy): the meter outlives done until the sink's
            # buffered tail played out, then hides.
            out["s2_done_stream_draining"] = bool(controller.streamActive)
            out["s2_drained_stream_inactive"] = wait_for(
                lambda: not controller.streamActive, timeout_ms=3000
            )
            out["s2_done_inactive"] = not controller.streamActive
            out["s2_done_waveform_hidden"] = not bool(p_wv.property("visible"))
            out["s2_history_cleared_on_end"] = int(p_wv.property("historyCount")) == 0
            out["s2_progress_final"] = float(controller.progress)
            # Export affordance restored after BOTH sessions.
            out["export_ok_after_both"] = controller.exportWav("")
            out["last_export_path"] = controller.lastExportPath
        elif scenario == "studio_load":
            # Studio surface contract: objectNames exist, feeder buttons ride
            # on all three tabs, and the fake project drives every binding.
            # Native dialogs stay closed headless (same policy as export).
            bridge.setCurrentTab("audiobook")
            app.processEvents()
            bridge.setCurrentTab("studio")
            app.processEvents()
            studio_tab = find("studioTab")
            present = {o.objectName() for o in studio_tab.findChildren(QObject)}
            present.add(studio_tab.objectName())
            out["missing"] = sorted(
                {
                    "studioTab",
                    "studioWaveform",
                    "studioOpStack",
                    "studioClipList",
                    "studioPreviewButton",
                    "studioExportButton",
                }
                - present
            )
            out["feeder_buttons"] = len(window.findChildren(QObject, "studioButton"))
            # FR-1.5 copy: the feeder action reads "Mở trong Studio" — the
            # visible label, or the accessible name of the icon-only variant.
            out["feeder_labels"] = sorted(
                str(b.property("text")) or str(b.property("accessibleLabel"))
                for b in window.findChildren(QObject, "studioButton")
            )
            # Empty state: the three guide cards must be one row or one per
            # row — never the 2+1 wrap that read as a broken layout (the card
            # width used to be computed from the page column, ignoring the
            # enclosing card's own padding).
            guide_cards = [
                i for i in item_walk(window_items) if i.objectName() == "studioGuideCard"
            ]
            out["guide_cards"] = len(guide_cards)
            out["guide_rows"] = len(
                {round(float(i.mapToScene(QPointF(0, 0)).y())) for i in guide_cards}
            )
            out["guide_widths"] = sorted({round(float(i.property("width"))) for i in guide_cards})
            op_stack = studio_tab.findChildren(QObject, "studioOpStack")[0]
            out["content_visible_before"] = bool(op_stack.property("visible"))
            out["opened"] = bool(controller.openInStudio("text", "hello"))
            app.processEvents()
            out["open_calls"] = list(controller.studio_open_calls)
            out["clips"] = qjs_to_py(controller.studioClips)
            # Provenance (Task 6.3): every clip row names the engine that
            # produced its audio; a clip with no recorded identity reads as
            # VieNeu (the legacy rule), and its language chip stays hidden.
            # (Repeater delegates come back in reverse tree order, so the
            # rows are sorted by their on-screen position.)
            def in_row_order(name):
                items = ifind(name)
                items.sort(key=lambda i: float(i.mapToScene(QPointF(0, 0)).y()))
                return items

            out["clip_profiles"] = [i.property("text") for i in in_row_order("studioClipProfile")]
            out["clip_languages"] = [
                i.property("text")
                for i in in_row_order("studioClipLanguage")
                if i.property("visible")
            ]
            out["regen_banner_hidden"] = not bool(
                studio_tab.findChildren(QObject, "studioRegenProfileBanner")[0].property("visible")
            )
            # A refused re-synthesis arms the required profile: the banner names
            # it and its button performs the switch.
            controller._studio_regen_profile = "qwen_base_0_6b"
            controller._studio_regen_profile_label = "Qwen3-TTS Base 0.6B"
            controller.studioRegenProfileChanged.emit()
            app.processEvents()
            banner = studio_tab.findChildren(QObject, "studioRegenProfileBanner")[0]
            out["regen_banner_visible"] = bool(banner.property("visible"))
            out["regen_banner_text"] = studio_tab.findChildren(
                QObject, "studioRegenProfileLabel")[0].property("text")
            switch_button = studio_tab.findChildren(
                QObject, "studioSwitchToRegenProfileButton")[0]
            out["regen_switch_text"] = switch_button.property("text")
            click_item(switch_button)
            app.processEvents()
            out["regen_switch_calls"] = list(controller.studio_switch_calls)
            out["regen_banner_hidden_after"] = not bool(banner.property("visible"))
            out["envelope_len"] = len(qjs_to_py(controller.studioEnvelope))
            out["content_visible_after"] = bool(op_stack.property("visible"))
            out["waveform_len"] = len(
                qjs_to_py(
                    studio_tab.findChildren(QObject, "studioWaveform")[0].property(
                        "envelope"
                    )
                )
            )
            out["preview_enabled"] = bool(
                studio_tab.findChildren(QObject, "studioPreviewButton")[0].property(
                    "enabled"
                )
            )
            studio_tab.findChildren(QObject, "studioPreviewButton")[0].click()
            app.processEvents()
            out["preview_calls"] = controller.studio_preview_calls
            # A gain drag STAGES (no push); the one apply button commits.
            gain_slider = studio_tab.findChildren(QObject, "studioGainSlider")[0]
            gain_slider.setProperty("value", 1.5)
            gain_slider.moved.emit()
            app.processEvents()
            out["gain_calls"] = controller.studio_gain_calls
            out["stage_gain_calls"] = controller.studio_stage_gain_calls
            apply_button = studio_tab.findChildren(QObject, "studioApplyButton")[0]
            out["apply_text"] = apply_button.property("text")
            apply_button.click()
            app.processEvents()
            out["apply_calls"] = controller.studio_apply_calls
            controller._studio_controls = {
                "gain": 3.0,
                "speed": 1.25,
                "gap": 900,
                "fade": 350,
                "fadeIn": 350,
                "fadeOut": 150,
            }
            controller.studioControlsChanged.emit()
            app.processEvents()
            out["restored_controls"] = {
                name: studio_tab.findChildren(QObject, name)[0].property("value")
                for name in (
                    "studioGainSlider",
                    "studioSpeedSlider",
                    "studioGapSlider",
                    "studioFadeInSlider",
                    "studioFadeOutSlider",
                )
            }
            controller._studio_controls = {
                "gain": 3.0,
                "speed": 1.0,
                "gap": 500,
                "fade": 200,
                "fadeIn": 0,
                "fadeOut": 0,
            }
            controller.studioControlsChanged.emit()
            app.processEvents()
            out["controls_after_speed_undo"] = {
                name: studio_tab.findChildren(QObject, name)[0].property("value")
                for name in ("studioGainSlider", "studioSpeedSlider")
            }

            # ── Redesign contract (epic VieNeuTTSApp-3cl) ───────────────
            # Elements the redesign introduced: pinned dock, range toolbar,
            # per-clip delete, clickable history chips, quick export, keys.
            visual_names = {i.objectName() for i in item_walk(window_items)}
            object_names = {o.objectName() for o in studio_tab.findChildren(QObject)}
            out["missing_new"] = sorted(
                {
                    "studioTransportDock",
                    "studioSelectionBar",
                    "studioDeleteClipButton",
                    "studioOpBaseChip",
                    "studioQuickExportButton",
                    "studioShortcutPlay",
                    "studioShortcutStop",
                    "studioShortcutSeekBack",
                    "studioShortcutSeekForward",
                }
                - visual_names
                - object_names
            )
            out["shortcut_enabled"] = {
                name: bool(studio_tab.findChild(QObject, name).property("enabled"))
                for name in ("studioShortcutPlay", "studioShortcutStop")
            }
            # The dock must describe the clip it is playing, not the mix.
            waveform = studio_tab.findChildren(QObject, "studioWaveform")[0]
            dock_target = studio_tab.findChild(QObject, "studioDockTarget")
            clip_plays = sorted(
                (i for i in item_walk(window_items) if i.objectName() == "studioClipPlayButton"),
                key=lambda i: float(i.mapToScene(QPointF(0, 0)).y()),
            )
            out["clip_play_buttons"] = len(clip_plays)
            click_item(clip_plays[1])
            app.processEvents()
            out["clip_preview_calls"] = list(controller.studio_preview_clip_calls)
            out["audition_id"] = str(controller.studioClipPlayingId)
            out["audition_duration_ms"] = waveform.property("durationMs")
            out["audition_envelope_first"] = qjs_to_py(waveform.property("envelope"))[0]
            out["audition_target_text"] = dock_target.property("text")
            click_item(clip_plays[1])
            app.processEvents()
            out["audition_after_stop"] = str(controller.studioClipPlayingId)
            out["audition_envelope_after_stop"] = qjs_to_py(waveform.property("envelope"))[0]
            out["audition_target_after_stop"] = dock_target.property("text")

            # Range select → the host commits ms, and the range is dropped
            # again so a stale band cannot be applied twice.
            out["selection_hidden_initially"] = not bool(
                studio_tab.findChild(QObject, "studioSelectionBar").property("visible")
            )
            waveform.selectionChanged.emit(0.25, 0.75)
            app.processEvents()
            out["selection_bar_visible"] = bool(
                studio_tab.findChild(QObject, "studioSelectionBar").property("visible")
            )
            out["selection_label"] = studio_tab.findChild(
                QObject, "studioSelectionLabel"
            ).property("text")
            studio_tab.findChild(QObject, "studioTrimSelectionButton").click()
            app.processEvents()
            out["trim_range_calls"] = [list(c) for c in controller.studio_trim_range_calls]
            out["selection_bar_after_trim"] = bool(
                studio_tab.findChild(QObject, "studioSelectionBar").property("visible")
            )
            waveform.selectionChanged.emit(0.0, 0.5)
            app.processEvents()
            studio_tab.findChild(QObject, "studioCutSelectionButton").click()
            app.processEvents()
            out["cut_range_calls"] = [list(c) for c in controller.studio_cut_range_calls]

            # Per-clip delete, and a history chip that drops every later step.
            delete_buttons = sorted(
                (i for i in item_walk(window_items) if i.objectName() == "studioDeleteClipButton"),
                key=lambda i: float(i.mapToScene(QPointF(0, 0)).y()),
            )
            out["delete_buttons"] = len(delete_buttons)
            click_item(delete_buttons[0])
            app.processEvents()
            out["delete_calls"] = list(controller.studio_delete_calls)

            from shiboken6 import Shiboken

            def clip_rows():
                return {
                    Shiboken.getCppPointer(i)[0]
                    for i in item_walk(window_items)
                    if i.objectName() == "studioClipRow"
                }

            clip_rows_before = clip_rows()
            controller._studio_ops = [
                {
                    "index": 0,
                    "name": "Chuẩn hóa",
                    "desc": "Chuẩn hóa đỉnh (100%)",
                    "kind": "normalize",
                }
            ]
            controller.studioProjectChanged.emit()
            app.processEvents()
            # Row-level clip model (perf 6.4): an op push, and a re-generated
            # clip (one row's text changes), keep every clip row alive.
            out["clip_rows_before_op"] = len(clip_rows_before)
            out["clip_rows_survive_op"] = clip_rows() == clip_rows_before
            regen = [dict(c) for c in controller._studio_clips]
            regen[0]["text"] = "đoạn tạo lại"
            controller._studio_clips = regen
            controller.studioProjectChanged.emit()
            app.processEvents()
            out["clip_rows_survive_regen"] = clip_rows() == clip_rows_before
            out["last_op_tooltip"] = studio_tab.findChild(
                QObject, "studioUndoButton"
            ).property("tooltipText")
            out["op_chips"] = len(
                [i for i in item_walk(window_items) if i.objectName() == "studioOpChip"]
            )
            studio_tab.findChild(QObject, "studioOpBaseChip").click()
            app.processEvents()
            out["revert_calls"] = list(controller.studio_revert_calls)

            regen_targets = [
                i
                for i in item_walk(window_items)
                if i.objectName() == "studioRegenButton"
            ]
            ordered = sorted(
                regen_targets, key=lambda i: float(i.mapToScene(QPointF(0, 0)).y())
            )
            out["regen_buttons"] = len(regen_targets)
            click_item(ordered[0])
            app.processEvents()
            confirm_targets = studio_tab.findChildren(
                QObject, "studioRegenConfirmButton"
            )
            if confirm_targets:
                click_item(confirm_targets[0])
                app.processEvents()
            out["regen_calls"] = controller.studio_regen_calls
            controller.hasArtifact = True
            app.processEvents()
            studio_tab.findChildren(QObject, "studioOpenButton")[0].click()
            app.processEvents()
            out["open_calls_after_cta"] = controller.studio_open_calls

        if getattr(controller, "_worker", None) is not None:  # noqa: SLF001 - teardown
            # Real-controller scenarios own a worker thread; stop it cleanly so
            # subprocess teardown never races an in-flight inference.
            controller.shutdown()

        results[scenario] = out
        # Deterministic engine teardown before the next scenario
        # reuses this process (one QGuiApplication per process).
        from vienetts_app.app import _teardown_qml

        _teardown_qml(app, engine)
        window = None
        engine = None
        gc.collect()
        app.processEvents()

    print("RESULT:" + json.dumps(results))
    """
)


def _timeout_failure(exc: subprocess.TimeoutExpired) -> str:
    # The driver's faulthandler dump and per-scenario markers land on
    # stderr; surface them instead of the bare TimeoutExpired command line.
    err = exc.stderr or b""
    if isinstance(err, bytes):
        err = err.decode("utf-8", "replace")
    return f"driver timed out after {exc.timeout}s; stderr tail:\n{err[-12000:]}"


def run_driver(tmp_path, scenarios: list[str]) -> dict[str, dict]:
    # The driver is ~30 KB of Python — Windows CreateProcess caps the whole
    # command line at ~32 KB (WinError 206), so it must run from a file, not
    # `python -c`. Script mode drops cwd from sys.path, hence PYTHONPATH.
    driver_path = tmp_path / "_driver.py"
    driver_path.write_text(DRIVER, encoding="utf-8")
    repo_root = Path(__file__).resolve().parents[2]
    env = {
        **os.environ,
        "QT_QPA_PLATFORM": "offscreen",
        # Root for repo-level imports, src so a SHARED venv (editable install
        # pinned to another checkout/worktree) still resolves THIS tree's
        # package first — a no-op when the venv's editable target is this repo.
        "PYTHONPATH": os.pathsep.join([str(repo_root), str(repo_root / "src")]),
    }
    try:
        proc = subprocess.run(
            [sys.executable, str(driver_path), str(tmp_path), ",".join(scenarios)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
            # Streaming scenarios start a real worker thread; bound the wait.
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        pytest.fail(_timeout_failure(exc))
    assert proc.returncode == 0, proc.stderr
    (line,) = (ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT:"))
    return json.loads(line.removeprefix("RESULT:"))


class TestTextParagraphTabSmoke:
    """The Text tab and paragraph workspace as four parallel items.

    Each test owns its driver subprocess (one QGuiApplication per process),
    so ``-n auto`` spreads them over workers instead of serialising every
    surface behind one ~15 s item. The driver records the text-tab flows
    under the ``text_group`` run and the paragraph generate/inspector pair
    under ``generate_flow``.
    """

    @pytest.mark.slow
    def test_text_surface_picker_stream_export_and_import(self, tmp_path) -> None:
        results = run_driver(tmp_path, ["text_group"])
        result = results["load"]
        # ⚑ contract: every named element exists under the real Main.qml.
        assert result["missing"] == []
        # Flat picker model: group headers (id "") then prefixed voices.
        assert result["flat_ids"] == ["", "adam_north", "eva_north", "", "my_clone"]
        labels = result["flat_labels"]
        assert "▸ Bắc" in labels
        assert "▸ Đã sao chép" in labels
        assert "— Adam — Nam · Bắc · Ấm áp" in labels
        assert "— my_clone" in labels
        # Preselection: currentIndex lands on defaultVoice.
        assert result["current_index"] == 1
        assert result["selected_voice"] == "adam_north"
        # FR-2.3: the voice/controls card is gone; each of its controls lives
        # exactly once in the Text tab's pinned TransportDock.
        assert result["text_dock_counts"] == dict.fromkeys(result["text_dock_counts"], 1)
        assert result["text_dock_owner"] is True
        assert result["old_card_title_visible"] == []
        # AC-3: at the default 1120x740 window, Tạo âm thanh is fully on
        # screen above the status bar with NO scrolling — and stays there with
        # a long text, because the dock is outside the scroll area.
        assert result["window_size"] == [1120, 740]
        for key in ("generate_on_screen_empty", "generate_on_screen_long"):
            rect = result[key]
            assert rect["visible"] is True, key
            assert rect["left"] >= 0 and rect["top"] >= 0, (key, rect)
            assert rect["right"] <= 1120, (key, rect)
            assert rect["bottom"] <= rect["status_top"], (key, rect)
            assert rect["scroll_y"] == 0, (key, rect)
        # The editor card takes the height the dock leaves (not a fixed 200).
        assert result["generate_on_screen_empty"]["editor_height"] > 200

        # Merged from para_load: the same surface contract on the createTab
        # subtree, read in the same engine after the text-tab surface.
        para = results["load"]["para"]
        # ⚑ contract: every named element exists under the createTab subtree.
        assert para["missing"] == []
        # Same grouped picker contract as the compose mode (headers non-selectable).
        assert para["flat_ids"] == ["", "adam_north", "eva_north", "", "my_clone"]
        assert para["selected_voice"] == "adam_north"

        # Merged from stream_bindings: the WaveformIndicator / PlaybackWaveform
        # binding contract (FR-4.5) — the host flips controller properties and
        # QML picks them up via NOTIFY (generate routing is asserted below).
        result = results["stream_bindings"]
        # Idle: hidden, inactive, empty rolling history at level 0.
        assert result["waveform_hidden_initially"] is True
        assert result["component_inactive_initially"] is True
        assert result["level_initial"] == 0.0
        assert result["history_initial"] == 0
        assert result["bar_count_declared"] > 0
        # Session live → visible + active; levels roll into bounded history.
        assert result["waveform_visible_during"] is True
        assert result["component_active_during"] is True
        assert result["level_bound_latest"] == 0.85  # last NOTIFY wins binding
        assert result["history_after_pushes"] == 3  # one bar per level change
        # Session end → history cleared to the flat baseline, hidden again.
        assert result["history_cleared_on_end"] == 0
        assert result["waveform_hidden_after"] is True
        assert result["component_active_after"] is False
        # PlaybackWaveform owns the slot once audio exists (no live stream):
        # idle dim overview, live playhead during replay, gone with the audio.
        assert result["overview_hidden_without_audio"] is True
        assert result["overview_visible_with_audio"] is True
        assert result["overview_bucket_count"] == 4
        assert result["overview_hidden_during_stream"] is False
        assert result["overview_visible_during_replay"] is True
        assert result["overview_active_during_replay"] is True
        assert result["meter_hidden_during_replay"] is True
        assert result["position_bound"] == 0.25
        assert result["overview_visible_after_replay"] is True
        assert result["overview_inactive_after_replay"] is True
        assert result["overview_hidden_after_audio_cleared"] is True
        # Document-mode streaming bindings (FR-4.4/4.5): same contract, scoped to
        # the paragraph subtree by pfind.
        result = results["stream_bindings"]["para"]
        assert result["waveform_hidden_initially"] is True
        assert result["component_inactive_initially"] is True
        assert result["history_initial"] == 0
        assert result["waveform_visible_during"] is True
        assert result["component_active_during"] is True
        assert result["level_bound_latest"] == 0.7
        assert result["history_after_push"] == 1
        assert result["history_cleared_on_end"] == 0
        assert result["waveform_hidden_after"] is True

        result = results["voice_picker_popup"]
        assert result["opened"] is True
        assert result["popup_visible"] is True
        assert result["selected_voice_label"] == "Adam — Nam · Bắc · Ấm áp"
        assert result["filter_found"] == 1
        assert result["filter_visible"] is True
        assert set(result["filtered_visible_rows"]) == {
            "▸ Bắc",
            "— Eva — Nữ · Bắc · Rõ ràng",
        }
        assert len(result["filtered_visible_rows"]) == 2
        assert result["filtered_total_rows"] == 2
        assert result["filtered_zero_height_rows"] == 0
        # 32 (group) + 4 (spacing) + 56 (row) = 92 px; no hidden-row gaps.
        assert result["filtered_content_height"] == pytest.approx(92.0, abs=4.0)
        assert result["selected_unchanged_after_filter"] is True
        assert result["rows_contained"] is True
        assert result["closed_before_reopen"] is True
        assert result["closed"] is True
        assert result["audition_button_count"] >= 1
        assert result["audition_button_for_first_row"] is True
        assert result["audition_calls"] == ["adam_north"]
        assert result["audition_state"] == "playing"
        assert result["audition_voice"] == "adam_north"
        assert result["popup_still_open"] is True

        result = results["export_flow"]
        assert result["export_disabled_without_audio"] is True
        assert result["quick_disabled_without_audio"] is True
        assert result["play_disabled_without_audio"] is True
        assert result["export_enabled_with_audio"] is True
        assert result["quick_enabled_with_audio"] is True
        # Phát replays WITHOUT any export (the 2026-08-28 flow change).
        assert result["play_enabled_with_audio"] is True
        assert result["play_text"] == "Phát"
        assert result["replay_calls"] == 1
        assert result["stop_replay_calls"] == 0
        assert result["playback_played"] == []  # replay rides the stream sink, not the file player
        # Quick save (the dock's Lưu nhanh) routes through exportAudio("") in
        # the default format (WAV) and writes a real WAV; exportWav is unused.
        assert result["export_audio_calls"] == [["", "wav"]]
        assert result["export_calls"] == []
        assert result["last_export_path"].endswith(".wav")
        assert result["wav_exists"] is True
        assert result["play_enabled_after"] is True
        # Replay toggle: button becomes Dừng and stops instead of replaying.
        assert result["stop_text"] == "Dừng"
        assert result["stop_replay_calls_after_toggle"] == 1

        result = results["error_flow"]
        assert result["error_notice_tone"] == "error"
        assert result["error_hidden_initially"] is True
        assert result["error_visible"] is True
        assert result["error_text"] == "Lỗi tổng hợp: không đủ bộ nhớ"
        assert result["error_hidden_after_clear"] is True
        assert result["toast_hidden_initially"] is True
        assert result["toast_visible_on_cancel"] is True
        assert result["toast_text"] == "Đã hủy"
        assert result["toast_hidden_after_timeout"] is True

        result = results["para_import"]
        expected = "Xin chào\nThế giới"
        # QUrl → decoded local path, as the dialog's onAccepted supplies it.
        assert result["local_path_matches"] is True
        # importPath (the onAccepted entry point) ran without opening the
        # native dialog.
        assert result["invoked"] is True
        assert result["import_calls"] == [result["local_path"]]
        assert result["editor_matches"] is True
        # Live char counter reflects the imported text (computed, not hardcoded).
        assert result["char_count_text"] == f"{len(expected)} ký tự"
        assert result["char_count_expected"] == len(expected)
        assert result["generate_enabled_after"] is True
        assert result["error_hidden"] is True
        # FR-1.5: clear → Ctrl+Z restores the text and its derived state.
        assert result["words_before_clear"] == 4
        assert result["clear_text"] == ""
        assert result["clear_words"] == 0
        assert result["clear_generate_enabled"] is False
        assert result["undo_text"] == expected
        assert result["undo_char_count"] == f"{len(expected)} ký tự"
        assert result["undo_words"] == result["words_before_clear"]
        assert result["undo_generate_enabled"] is True

    @pytest.mark.slow
    def test_paragraph_generate_and_inspector_bindings(self, tmp_path) -> None:
        # One subprocess: the inspector reads are recorded by the same
        # generate_flow run that drives the Text tab generate path.
        results = run_driver(tmp_path, ["generate_flow"])
        result = results["generate_flow"]
        # Generate is wired through the STREAMING slot (FR-4.3): same
        # (text, voice) payload the batch seam used to receive, but
        # slot_hits proves which submit path ran.
        assert result["initial_generate_enabled"] is False
        assert result["filled_generate_enabled"] is True
        # Script-aware metric chip (bead m9mr): Chinese writes without
        # spaces, so the old whitespace split showed "1 từ · 28 ký tự · ~1s".
        # 23 Han characters (full stops are not words) -> ~6s at 240/min.
        assert result["cjk_metrics_text"] == "23 từ · 28 ký tự · ~6s"
        # Debounced chip (perf_hardening FR-2.5): 28 keystrokes, zero metric
        # passes while typing, then exactly one pass over the settled text.
        assert result["metrics_calls_during_burst"] == 0
        assert result["metrics_calls_after_burst"] == [
            "你好。世界。今天天气很好。我们一起去公园散步吧。谢谢你。"
        ]
        # Space-delimited Vietnamese keeps the old numbers exactly
        # (4 tokens, 17 chars, max(1, round(4 / 2.5)) = 2s).
        assert result["vi_metrics_text"] == "4 từ · 17 ký tự · ~2s"
        assert result["generate_calls"] == [["Xin chào thế giới", "adam_north"]]
        assert result["slot_hits"] == ["generateStream"]
        # Busy state: the dock's Dừng REPLACES Tạo âm thanh in the same slot
        # (FR-2.2/2.3), with progress below; Generate's busy binding stays live.
        assert result["busy_generate_visible"] is False
        assert result["busy_generate_busy"] is True
        assert result["busy_cancel_visible"] is True
        assert result["busy_cancel_text"] == "Dừng"
        assert result["busy_label_visible"] is True
        assert result["busy_progress_visible"] is True
        assert result["busy_progress_value"] == 0
        assert result["busy_progress_indeterminate"] is True
        assert result["busy_play_enabled"] is False
        assert result["cancel_calls"] == 1
        # Progress value transitions 0 → 0.5 → 1 with indeterminate clearing.
        assert result["progress_mid"] == 0.5
        assert result["indeterminate_mid"] is False
        assert result["progress_full"] == 1.0
        # Done: play enabled, busy UI reverts.
        assert result["play_enabled_after"] is True
        assert result["play_enabled_while_busy_with_artifact"] is True
        assert result["export_enabled_while_busy_with_artifact"] is True
        assert result["quick_enabled_while_busy_with_artifact"] is True
        assert result["progress_hidden_after"] is True
        assert result["cancel_hidden_after"] is True
        assert result["generate_visible_after"] is True

        # Merged from disabled_states: the blank/whitespace gating ran at the
        # top of this same engine. `filled_generate_enabled`,
        # `busy_generate_visible` and `busy_cancel_visible` are asserted above
        # (the merged flow re-records identical values).
        assert result["text_after_clear"] == ""
        assert result["text_after_undo"] == "Xin chào thế giới"
        assert result["whitespace_generate_enabled"] is False
        assert result["blank_action_hint"] == "Nhập văn bản để tạo âm thanh."
        assert result["filled_action_hint"] == "Tạo âm thanh trước khi phát hoặc xuất."
        assert result["idle_export_enabled"] is False
        assert result["idle_quick_enabled"] is False
        assert result["idle_play_enabled"] is False

        # Merged from para_generate (+para_cancel): the paragraph tab drives its
        # own facade through the same controller — the driver's reads are
        # pfind-scoped, so shared objectNames never resolve to the text tab.
        para = results["generate_flow"]["para"]
        long_text = "Đoạn thứ nhất.\n\nĐoạn thứ hai."
        assert para["cancel_hidden_idle"] is True
        assert para["initial_generate_enabled"] is False
        assert para["filled_generate_enabled"] is True
        assert para["generate_calls"] == [[long_text, "adam_north"]]
        # Document mode streams through the SAME seam as the Text tab now
        # (FR-4.4); the shared fake records which submit path ran.
        assert para["slot_hits"] == ["generateStream"]
        assert para["char_count_text"] == f"{len(long_text)} ký tự"
        # Busy state: Stop REPLACES Generate in the same slot (TransportDock,
        # FR-2.2) — one control per state, so at most one primary is visible.
        # Generate's busy binding stays live for the instant it reappears.
        assert para["busy_generate_visible"] is False
        assert para["busy_cancel_visible"] is True
        assert para["cancel_enabled_busy"] is True
        assert para["busy_generate_busy"] is True
        assert para["busy_label_visible"] is True
        assert para["busy_progress_visible"] is True
        assert para["busy_progress_value"] == 0
        assert para["busy_progress_indeterminate"] is True
        assert para["busy_play_enabled"] is False
        assert para["busy_import_enabled"] is False
        assert para["cancel_calls"] == 1
        # Progress 0 → 0.5 → 1 with indeterminate clearing.
        assert para["progress_mid"] == 0.5
        assert para["indeterminate_mid"] is False
        assert para["progress_full"] == 1.0
        # Done: play/export enabled (after an export path exists), UI reverts.
        assert para["play_enabled_after"] is True
        assert para["export_enabled_after"] is True
        assert para["play_enabled_while_busy_with_artifact"] is True
        assert para["export_enabled_while_busy_with_artifact"] is True
        assert para["progress_hidden_after"] is True
        assert para["cancel_hidden_after"] is True
        assert para["generate_visible_after"] is True

        # TransportDock (ui_shell_redesign Task 2.2): one bottom transport row.
        dock = para["dock"]
        # Voice chip: compact VoicePicker naming the current voice; a real
        # click opens the voice catalog.
        assert dock["chip_compact"] is True
        assert dock["chip_height"] >= 44
        assert dock["chip_label"] == "Adam"
        assert dock["chip_initials"] == "AD"
        assert dock["chip_accessible"] == "Đổi giọng đọc: Adam"
        assert dock["chip_click_opens"] is True
        assert dock["chip_closed"] is True
        # Ctrl+Enter / Ctrl+keypad-Enter submit; plain Enter types a newline.
        assert dock["ctrl_enter_calls"] == [[long_text, "adam_north"]]
        assert dock["ctrl_keypad_enter_calls"] == 2
        assert dock["enter_adds_newline"] is True
        assert dock["enter_generate_calls"] == 2
        # Busy: Stop ("Dừng", danger) in Generate's slot; Esc requests cancel.
        assert dock["busy_stop_text"] == "Dừng"
        assert dock["busy_stop_variant"] == "danger"
        assert dock["stop_same_width"] is True
        assert dock["busy_play_exists"] is True
        assert dock["esc_cancel_calls"] == 1
        # Export split: main part saves NOW in the default format.
        assert dock["export_text_wav"] == "Xuất WAV"
        assert dock["export_main_calls"] == [["", "wav"]]
        assert dock["menu_items_closed_resolve"] is True
        assert dock["export_menu_open"] is True
        assert dock["menu_texts"] == ["WAV", "MP3", "Lưu nhanh", "Lưu thành…"]
        assert dock["menu_min_height"] >= 44
        assert dock["wav_marked"] is True
        assert dock["menu_closed_after_pick"] is True
        assert dock["format_after_mp3"] == "mp3"
        assert dock["export_text_mp3"] == "Xuất MP3"
        assert dock["mp3_marked"] is True
        assert dock["quick_save_calls"] == [["", "mp3"]]
        # Studio hand-off is a quiet link-weight button.
        assert dock["studio_text"] == "Mở trong Studio"
        assert dock["studio_variant"] == "quiet"
        # Live playback lives in the overflow menu, bound to the controller.
        assert dock["live_in_inspector"] is True
        assert dock["live_in_dock"] == 0
        assert dock["overflow_gone"] is True
        assert dock["live_text"] == "Phát trực tiếp"
        assert dock["live_checked_initial"] is False
        assert dock["live_follows_controller"] is True
        assert dock["live_write_back"] is False
        assert dock["live_checked_after_click"] is False

        # Create inspector (FR-3.3 / AC-6): the current voice card, recents,
        # per-run settings; ONE selection shared with the dock chip.
        insp = para["inspector"]
        assert insp["chip_voice"] == "adam_north"
        assert insp["name"] == "Adam"
        assert insp["persona"] == "Nam · Miền Bắc · Ấm áp"
        assert insp["audition_calls"] == ["adam_north"]
        assert insp["audition_text_while_playing"] == "Dừng"
        assert insp["empty_visible_before"] is True
        assert insp["empty_visible_after"] is False
        # controller.recentVoices rendered in order (≤3), persona omitted
        # (not a dangling "·") for a clone without persona fields.
        assert insp["recent_names"] == ["Eva", "my_clone", "Adam"]
        assert insp["recent_personas"] == [
            ["Nữ · Miền Bắc · Dịu dàng"],
            [],
            ["Nam · Miền Bắc · Ấm áp"],
        ]
        assert all(h >= 44 for h in insp["recent_heights"]), insp["recent_heights"]
        assert insp["recent_audition_labels"] == [
            "Nghe thử Eva",
            "Nghe thử my_clone",
            "Nghe thử Adam",
        ]
        assert all(min(size) >= 44 for size in insp["recent_audition_sizes"])
        assert insp["after_select_chip"] == "eva_north"
        assert insp["after_select_name"] == "Eva"
        assert insp["after_select_persona"] == "Nữ · Miền Bắc · Dịu dàng"
        assert insp["after_select_chip_label"] == "Eva"
        assert insp["clone_name"] == "my_clone"
        assert insp["clone_persona_visible"] is False
        assert insp["row_audition_calls"] == ["adam_north"]
        assert insp["change_opens"] == ["voices", "library", False]
        # The sliders write the existing settings and follow them back.
        assert insp["speed_written"] == pytest.approx(1.25)
        assert insp["pause_written"] == pytest.approx(1.0)
        assert insp["speed_value_text"] == "1.25×"
        assert insp["pause_value_text"] == "1.00 s"
        # Task 6.1 slider debounce: no writes while pressed=True during drag,
        # single commit on release, and debounced commit on non-drag moves.
        assert insp["speed_writes_during_drag"] == []
        assert insp["speed_writes_after_release"] == [pytest.approx(1.8)]
        assert insp["speed_writes_before_debounce"] == []
        assert insp["speed_writes_after_debounce"] == [pytest.approx(1.35)]
        assert insp["pause_writes_during_drag"] == []
        assert insp["pause_writes_after_release"] == [pytest.approx(1.25)]
        assert insp["pause_writes_before_debounce"] == []
        assert insp["pause_writes_after_debounce"] == [pytest.approx(0.65)]
        assert insp["speed_follows"] == pytest.approx(1.0)
        assert insp["pause_follows"] == pytest.approx(0.15)
        # ≥1000 px window: a right column; below it, stacked under the editor.
        assert insp["wide_window"] == 1120
        assert insp["wide_inspector"][0] >= insp["wide_editor"][2], insp
        assert insp["narrow_inspector"][1] >= insp["narrow_editor"][3], insp
        assert insp["narrow_beside_slot_visible"] is False

    @pytest.mark.slow
    def test_paragraph_import_guard_without_controller_slot(self, tmp_path) -> None:
        results = run_driver(tmp_path, ["para_import_guard"])
        result = results["para_import_guard"]
        # Missing importDocument on the controller must not crash the tab:
        # the error label explains and the editor stays untouched.
        assert result["invoked"] is True
        assert result["error_visible"] is True
        assert result["error_text"] == "Không thể nhập tệp"
        assert result["editor_unchanged"] is True
        assert result["no_import_recorded"] is True

    @pytest.mark.slow
    def test_paragraph_batch_queue_and_subtitle_surface(self, tmp_path) -> None:
        results = run_driver(tmp_path, ["para_group"])
        result = results["para_batch"]
        # Two exclusive surfaces behind one mode switch: the document editor
        # owns "document" mode (where the legacy "paragraph" alias lands), the
        # file queue owns "files". Within the queue mode the empty-state hint
        # shows, the file list is hidden, and run-all is disabled with nothing
        # pending.
        assert result["mode_initial"] == "document"
        assert result["editor_card_visible_in_text"] is True
        assert result["card_hidden_in_text"] is True
        assert result["mode_after_switch"] == "files"
        assert result["editor_card_hidden_in_files"] is True
        # The page header and the mode switch sit at identical scene
        # coordinates in every mode. The stale-scroll leg runs at a short
        # window height where document mode really scrolls: the header is
        # pinned above the workspace, so a real offset leaves it in place,
        # and the switch drops that offset (not vacuous: it was > 0).
        baseline = result["pos_text"]
        for key in (
            "pos_files",
            "pos_srt",
            "pos_text_again",
            "pos_files_restored",
            "pos_files_populated",
        ):
            assert result[key] == baseline
        assert result["page_max_scroll"] >= 1.0
        assert result["pos_after_stale"] == result["pos_short_text"]
        assert result["pos_stale"] == result["pos_short_text"]
        assert result["content_y_stale"] >= 1.0
        assert result["content_y_after_switch"] == 0.0
        assert result["card_visible"] is True
        # None when the enum has no property converter (see driver comment);
        # the multi-select source is pinned in BatchQueueCard.qml.
        assert result["dialog_file_mode"] in (
            None,
            1,  # QQuickFileDialog::OpenFiles (OpenFile=0, OpenFiles=1, SaveFile=2)
        )
        assert result["empty_list_hidden"] is True
        assert result["empty_hint_visible"] is True
        # Nothing pending → run-all disabled.
        assert result["run_all_disabled_empty"] is True
        # Populated queue: list + summary live, run-all enabled.
        assert result["list_visible_populated"] is True
        assert result["run_all_enabled_populated"] is True
        assert result["summary_text"] == "1/2 tệp"
        assert result["batch_rows_before"] == 2
        assert result["batch_rows_survive_update"] is True
        assert result["batch_row0_status"] == "rendering"
        # Footer actions reach the fake controller.
        assert result["run_all_calls"] == 1
        # Dialog accept path: card-level URL conversion (the regression pin)
        # and accept() reaching addFiles at all (selection itself can't be
        # preloaded into the offscreen fallback dialog).
        assert result["card_tolocalpath_matches"] is True
        assert result["dialog_accept_reached_controller"] is True
        # Drop routing: 2 urls feed the queue verbatim (the LAST call — the
        # accept-probe above records one earlier empty call).
        assert result["multi_drop_invoked"] is True
        dropped = result["multi_drop_added"][-1]
        assert len(dropped) == 2
        # …1 url keeps today's editor-import behavior.
        assert result["single_drop_invoked"] is True
        assert result["editor_changed_by_single_drop"] is True

        # SRT mode must resolve the `subtitleController` context property.
        # SubtitleCard inherits AppCard's `subtitle` header string, so any read
        # of the old `subtitle` context name binds the STRING and the surface
        # silently stays unloaded. The fake's loaded=True/50-cue surface only
        # shows through the renamed property; the Escape shortcut must cancel
        # an SRT render via cancelRender and a regular job via controller.cancel.
        result = results["srt_surface"]
        assert result["card_available"] is True
        assert result["card_loaded"] is True
        assert result["cue_list_visible"] is True
        assert result["cue_model_count"] == 50
        assert result["empty_hint_hidden"] is True
        # activeCueChanged scrolls the list to the active cue and the delegate
        # highlight binds index === subtitleController.activeCue.
        assert result["initial_content_y"] == 0
        assert result["follow_scroll_content_y"] > 0
        assert result["active_rows"] == 1
        # Rate slider writes once per gesture (perf_hardening FR-2.6): a
        # 10-step drag writes nothing until release, then exactly once; three
        # keyboard steps collapse into one debounced write.
        assert result["rate_slider_pressed"] is True
        assert result["rate_sets_while_dragging"] == []
        assert result["rate_sets_after_release"] == [result["rate_cap_after_release"]]
        assert result["rate_cap_after_release"] > 1.5
        assert result["rate_sets_during_keys"] == []
        assert result["rate_sets_after_keys"] == [round(result["rate_cap_after_release"] - 0.15, 2)]
        # Export gating: SRT export requires a rendered track, and an in-flight
        # export disables every mutating control on the card.
        assert result["srt_export_enabled_rendered"] is True
        assert result["srt_export_disabled_unrendered"] is True
        assert result["exporting_disables_controls"] is True
        # Play affordance: no track yet advertises render-then-play.
        assert result["play_label_no_track"] == "Tạo và phát"
        assert result["play_label_has_track"] == "Phát"
        assert result["export_label_wav"] == "Xuất WAV"
        assert result["export_label_mp3"] == "Xuất MP3"
        # Escape: disabled idle, cancelRender while SRT renders, controller
        # cancel for the regular busy path.
        assert result["escape_found"] is True
        assert result["escape_disabled_idle"] is True
        assert result["escape_enabled_srt_rendering"] is True
        assert result["srt_cancel_render_calls"] == 1
        assert result["controller_cancel_calls"] == 0
        assert result["escape_enabled_busy"] is True
        assert result["controller_cancel_calls_after"] == 1

        # …and the SRT voice picker rides the same capability seam as the other
        # surfaces. Its instance-level `enabled` (available/busy/exporting)
        # REPLACES the component's own gate, so the capability fact is re-read:
        # Qwen Base offers only enrolled clones, and before its first
        # enrollment the picker reads unavailable with the reason while the
        # render action is blocked for it.
        assert result["vieneu_picker_enabled"] is True
        assert result["vieneu_picker_ids"] == ["", "adam_north", "eva_north", "", "my_clone"]
        base_empty = result["base_empty_picker"]
        assert base_empty["enabled"] is False
        assert "giọng đã sao chép" in base_empty["reason"]
        assert base_empty["render_enabled"] is False
        assert base_empty["render_reason"] == base_empty["reason"]
        assert result["base_clone_picker"] == {"enabled": True, "flat_ids": ["", "clone_1"]}
        assert result["video_dubbing_controls"] == {
            "embed_states": [
                [True, 0, ""],
                [True, 1, "Phụ đề được "],
                [True, 0, "Định dạng AV"],
                [False, 0, ""],
            ],
            "import_video_btn": True,
            "video_bar_visible": True,
            "speaker_bar_visible": True,
            "ai_bar_visible": True,
            "export_video_btn": True,
            "cue_edit_icon": "edit",
            "popup_within_window": True,
        }
        # FR-7.2: a video with ffmpeg missing shows the install hint (with the
        # host's guidance) and its action opens Settings; attaching re-checks.
        hint = result["ffmpeg_hint"]
        assert hint["available"] is False
        assert hint["no_video"] is False
        assert hint["refresh_calls"] == ["refresh"]
        assert hint["missing"][0] is True
        assert "brew install ffmpeg" in hint["missing"][1]
        assert hint["installed"] is False
        assert result["asr_hint"] == {
            "ready": False,
            "missing": [True, "Chưa cài runtime whisper.cpp."],
            "no_video": False,
            "rechecks_on_attach": 1,
        }
        # Every Subtitles → Settings link lands on Mô hình (first visit too).
        assert result["settings_links"] == {
            "asr_hint": ["settings", "models"],
            "ai_settings_button": ["settings", "models"],
            "ffmpeg_hint": ["settings", "models"],
        }
        # FR-2.1: pinned dock outside the scroll area, primary reachable at the
        # documented 640×420 minimum, with progress + cancel affordances.
        assert result["dock_in_scroll"] is False
        assert result["dock_progress"] is True
        assert result["dock_cancel"] is True
        assert result["render_visible_at_640"] is True
        # FR-2.3: segmented Source/Prepare/Produce stages.
        assert result["stage_values"] == ["source", "prepare", "produce"]
        assert result["stage_default"] == "produce"
        assert result["stage_prepare"] == "prepare"
        assert result["cue_list_visible_prepare"] is True
        assert result["ai_bar_visible_prepare"] is True
        assert result["timing_panel_visible_prepare"] is False
        assert result["stage_produce"] == "produce"
        assert result["cue_list_visible_produce"] is True
        assert result["timing_panel_visible_produce"] is True
        # Task 5.1: every objectName that the extracted panels own still
        # resolves from the tab root after SubtitleCard lost its monolith.
        required_names = {
            "subtitleCard",
            "subtitleImportButton",
            "subtitleImportVideoButton",
            "subtitleImportDialog",
            "subtitleVideoDialog",
            "subtitleEmptyDropZone",
            "subtitleEmptyLauncher",
            "subtitleEmptyHint",
            "subtitleEmptyDropArea",
            "subtitleEmptyVideoCard",
            "subtitleEmptySrtCard",
            "subtitleEmptyDropHint",
            "subtitleVideoBar",
            "subtitleVideoLabel",
            "subtitleDiarizeToggle",
            "subtitleTranscribeButton",
            "subtitleClearVideoButton",
            "subtitleVideoMixCombo",
            "subtitleVideoBgGainField",
            "subtitleEmbedSrtToggle",
            "subtitleEmbedModeCombo",
            "subtitleEmbedHint",
            "subtitleOverrunHint",
            "subtitleVideoPreview",
            "subtitleVideoViewport",
            "subtitleVideoCaptionOverlay",
            "subtitleVideoCaptionToggle",
            "subtitleVideoPlayButton",
            "subtitleVideoScrubSlider",
            "subtitleVideoTimecodeLabel",
            "subtitleVideoAudioModeSwitch",
            "subtitleVideoCollapseButton",
            "subtitleVideoFallbackLabel",
            "subtitleAiBar",
            "subtitleAiGroupLabel",
            "subtitleCancelAiButton",
            "subtitleRefineAsrButton",
            "subtitleTranslateDubButton",
            "subtitleTranslateLanguageCombo",
            "subtitleFitTimingButton",
            "subtitleAiPrereqRow",
            "subtitleGlossaryToggle",
            "subtitleGlossaryField",
            "subtitleAiSettingsButton",
            "subtitleAiStageLabel",
            "subtitleAiProgressBar",
            "subtitleCueList",
            "subtitleCueScrollBar",
            "subtitleCueRow",
            "subtitleCueFitBadge",
            "subtitleCueSpeakerBadge",
            "subtitleCueEditButton",
            "subtitleCueSaveEditButton",
            "subtitleCueEditField",
            "subtitleCueEditSpeakerField",
            "subtitleSpeakerBar",
            "subtitleDiarizeButton",
            "subtitleSpeakerRow",
            "subtitleSpeakerSampleButton",
            "subtitleSpeakerVoicePicker",
            "subtitleUseCurrentVoiceForSpeakerButton",
            "subtitleCloneSpeakerButton",
            "subtitleTimingPanel",
            "subtitleStatsLabel",
            "subtitleHintLabel",
            "subtitleStatusLabel",
            "subtitleProgressBar",
            "subtitleRenderButton",
            "subtitleCancelButton",
            "subtitlePlayButton",
            "subtitleActionDock",
            "subtitleModeCombo",
            "subtitleRateSlider",
            "subtitleOffsetField",
            "subtitleMaxGapField",
            "subtitleMergeToggle",
            "subtitleVoicePicker",
            "subtitleLanguagePicker",
        }
        assert not (required_names - set(result["subtitle_names"])), sorted(
            required_names - set(result["subtitle_names"])
        )
        assert result["stage_disabled_when_empty"] == [True, False, False]
        assert result["stage_reasons_when_empty"] == [
            "",
            "Cần nhập tệp phụ đề hoặc video.",
            "Cần có phụ đề trước khi tạo âm thanh.",
        ]
        assert result["stage_blocked_when_empty"] == "source"
        # FR-2.4: two entry choices, one drop seam.
        assert result["launcher_visible"] is True
        assert result["launcher_cards_clickable"] == [True, True]
        assert result["drop_enabled_when_empty"] is True
        assert result["drop_accepted"] == [True, True]
        assert result["dropped_imports"] == [
            ["srt", "/tmp/demo.srt"],
            ["video", "/tmp/demo.mp4"],
        ]
        assert result["launcher_hidden_when_loaded"] is True
        # FR-2.5: monotonic window breakpoint + wrapping speaker row.
        assert result["page_max_width"] == 960
        assert result["wide_by_window_width"] == [False, False, True, True]
        assert result["cue_scrollbar"] is True
        assert result["speaker_picker_width_640"] > 0
        assert result["focus_follower_bound"] is True
        focus_keep = result["focus_visible_keeps_scroll"]
        assert focus_keep[0] > 0, focus_keep
        assert focus_keep[0] == focus_keep[1], focus_keep
        assert focus_keep[2] != "", focus_keep
        assert result["export_menu_clicks"] == [True, True, True]
        assert result["project_rows_visible"] == 2
        assert result["opened_project"] == "proj_a"
        assert result["removed_project"] in {"proj_a", "proj_b"}
        proj_dlg = result["projects_dialog_640"]
        assert 0 < proj_dlg["dialog_height"] <= proj_dlg["viewport_height"]
        assert proj_dlg["scroll_content_height"] > proj_dlg["scroll_height"]
        assert proj_dlg["scrollbar_visible"] is True
        assert proj_dlg["close_in_viewport"] is True
        assert proj_dlg["closed_by_footer"] is True
        assert result["action_calls"] == {
            "updateCue": 1,
            "cancelAiTask": 1,
            "runDiarization": 1,
            "playSpeakerSample": 1,
            "cloneSpeakerFromVideo": 1,
            "transcribeVideo": 1,
            "clearVideo": 1,
            "render": 1,
            "cancelRender": 1,
            "play": 1,
            "exportTrack": 1,
            "exportSrt": 1,
            "exportVideo": 1,
            "cancelExport": 1,
            "clear": 1,
            "openProject": 1,
            "removeProject": 1,
        }
        assert result["cue_height_tall_window"] > result["cue_height_short_window"]
        assert result["video_preview"] == {
            "visible_by_stage": [True, True, True],
            "two_col_prepare": True,
            "two_col_produce": True,
            "timing_below_video": True,
            "collapsed_at_640": True,
            "unrendered_seek_ms": 6000,
            "hidden_no_video": True,
        }
        # FR-3.1–3.4: ordered, labelled AI actions; explicit translate target;
        # one diarization control per stage; catalog-backed speaker casting.
        assert result["ai_group_label"]
        assert result["ai_order"] == [
            "subtitleRefineAsrButton",
            "subtitleTranslateDubButton",
            "subtitleFitTimingButton",
        ]
        assert all(result["ai_tooltips"])
        assert result["ai_cancel"] == {
            "visible": True,
            "enabled": False,
            "reason": "Không có tác vụ AI nào đang chạy.",
        }
        assert result["diarize_outside_ai_bar"] is True
        assert result["diarize_in_speaker_bar"] is True
        assert result["translate_options"] == ["", "vi", "en"]
        assert result["translate_target_after_pick"] == "en"
        assert result["ai_calls"] == [["translate_dub", "en"]]
        assert result["glossary_initial"] == "Minh -> Minh"
        assert result["glossary_calls"] == ["An -> An; SPEAKER_01 -> SPEAKER_02: anh - em"]
        assert result["speaker_calls"] == [[result["speaker_calls"][0][0], "voice_en_01"]]
        assert result["speaker_calls"][0][0] in ("SPEAKER_01", "SPEAKER_02")
        assert result["speaker_no_raw_field"] is True
        assert all(
            cls.startswith(("AppCard", "SubtitleCastPanel", "SubtitleVideoPreview"))
            for cls in result["panel_classes"].values()
        ), result["panel_classes"]
        assert all(result["progress_labels"].values()), result["progress_labels"]
        assert all(result["busy_reasons"].values()), result["busy_reasons"]
        assert result["hint"] == {
            "text": "Chưa có bản âm thanh — hãy tạo trước.",
            "visible": True,
        }
        assert result["banner"] == {
            "tone": "warning",
            "title": "Lưu ý",
            "action": "Đã hiểu",
        }
        assert result["banner_dismissed"] == {"calls": 1, "message": ""}
        assert result["primary_counts"] == {
            "cues_ready": 1,
            "rendering": 1,
            "rendered": 1,
            "stale": 1,
        }
        assert result["save_variant"] == "secondary"
        # FR-4.5: arrows move+seek the cue list; labels and tooltips exist;
        # focusing a below-the-fold control scrolls it into view.
        assert result["cue_seeks"] == [1, 2]
        assert all(result["accessible_labels"].values()), result["accessible_labels"]
        assert all(result["action_tooltips"].values()), result["action_tooltips"]
        assert result["focus_scroll_before"] == 0
        assert result["focus_scroll_after"] > 0


class TestCloningStudioTabSmoke:
    """Cloning, the voice library and Studio as separate parallel items.

    Each test owns its driver subprocess (one QGuiApplication per process),
    so the three surface families no longer serialise behind one ~13 s
    item. Studio re-synthesizes with the fake project, not with a clone
    enrolled by the cloning test, so they split cleanly.
    """

    @pytest.mark.slow
    def test_cloning_gate_enroll_denoise_and_capability(self, tmp_path) -> None:
        results = run_driver(tmp_path, ["clone_group"])
        # ── Cloning ────────────────────────────────────────────────────────
        result = results["clone_gate"]
        # ⚑ contract: every named element exists under the cloningTab subtree.
        assert result["missing"] == []
        assert result["header_found"] is True
        # Consent gate: the consent panel shows first with the acknowledgment
        # text; the cloning panel stays hidden until acknowledgeConsent() is
        # recorded and flips consentGiven.
        assert result["consent_visible"] is True
        assert result["clone_visible"] is False
        assert result["consent_text_found"] is True
        assert result["consent_calls"] == 1
        assert result["consent_visible_after"] is False
        assert result["clone_visible_after"] is True

        result = results["clone_disabled"]
        assert result["denoise_disabled_no_clip"] is True
        assert result["clone_disabled_no_clip"] is True
        assert result["denoise_enabled_with_clip"] is True
        # Clip set but empty (or whitespace-only) name → clone still disabled.
        assert result["clone_disabled_empty_name"] is True
        assert result["clone_disabled_whitespace_name"] is True
        assert result["clone_enabled"] is True
        # Busy locks every action (shared busy/progress contract).
        assert result["clone_disabled_busy"] is True
        assert result["denoise_disabled_busy"] is True
        assert result["busy_label_visible"] is True
        assert result["progress_visible_busy"] is True
        assert result["progress_indeterminate_busy"] is True
        # Task 6.1: CloningTab progressBar is AppProgressBar with gated indeterminateRunning.
        assert result["progress_is_app_progress_bar"] is True
        assert result["progress_indet_running_hidden"] is False
        assert result["progress_indet_running_busy"] is True
        assert result["progress_indet_running_determinate"] is False
        assert result["progress_indet_running_after_idle"] is False

        result = results["clone_denoise"]
        assert result["denoise_disabled_no_clip"] is True
        assert result["preview_hidden"] is True
        assert result["denoise_enabled_with_clip"] is True
        assert result["denoise_calls"] == [result["clip_label"]]
        # Async completion lands in previewPath → the play button appears and
        # routes through the global playback context property.
        assert result["preview_visible"] is True
        assert result["preview_enabled"] is True
        assert result["playback_played"] == [result["preview_path"]]
        # Shared error contract mirrors the other tabs.
        assert result["error_visible"] is True
        assert result["error_text"] == "Lỗi tạo giọng: tệp tham chiếu không hợp lệ"

        result = results["clone_remove"]
        # The cloned catalog group ("my_clone" from the seed catalog) renders
        # a row whose Xóa button wires controller.removeVoice(name).
        assert result["rows_before"] == ["my_clone"]
        assert result["confirm_visible"] is True
        assert result["remove_calls_before_confirm"] == []
        assert result["remove_calls_after_confirm"] == ["my_clone"]
        assert result["rows_after"] == []

        result = results["clone_flow"]
        # selectClip (the dialog's onAccepted seam) stores the clip; the
        # label mirrors it and clone stays disabled until BOTH clip and name.
        assert result["invoked"] is True
        assert result["clip_label"].endswith("ref.wav")
        assert result["clone_disabled_no_name"] is True
        assert result["clone_enabled"] is True
        # Clone button wires addVoice(trimmed name, selected clip, denoise,
        # transcript) — the capability-required reference text, "" on VieNeu.
        assert result["add_voice_calls"] == [["Giọng đọc truyện", result["clip_label"], True, ""]]
        # voicesChanged re-render: the newly enrolled row (my_clone was removed
        # above) shows in the cloned list.
        assert result["row_names"] == ["Giọng đọc truyện"]

        # Phase 6 Task 6.3: the surface follows the active engine's capability
        # entry. CustomVoice uses fixed speakers → no enrollment at all (the
        # notice names it, and neither gate nor workspace appears); VieNeu and
        # Base enroll, and only Base asks for the reference transcript.
        result = results["clone_capability"]
        custom = result["customvoice"]
        assert custom["notice_visible"] is True
        assert "Qwen3-TTS CustomVoice 0.6B" in custom["reason"]
        assert custom["panel_hidden"] is True
        assert custom["consent_hidden"] is True
        assert custom["rows"] == []

        vieneu = result["vieneu"]
        assert vieneu["notice_hidden"] is True
        assert vieneu["consent_visible"] is True
        assert vieneu["panel_hidden"] is True
        assert vieneu["transcript_hidden"] is True
        assert vieneu["cleanup_visible"] is False  # panel still behind the gate
        assert vieneu["cleanup_note_hidden"] is True
        assert vieneu["panel_visible"] is True
        assert vieneu["cleanup_visible_after"] is True
        assert vieneu["rows"] == ["my_clone"]
        assert vieneu["row_profiles"] == ["Hồ sơ: VieNeu-TTS v3 Turbo"]

        base = result["base"]
        assert base["notice_hidden"] is True
        assert base["panel_visible"] is True
        # The clone list is the ACTIVE profile's: VieNeu's clone is gone.
        assert base["rows"] == []
        assert base["transcript_visible"] is True
        assert "Qwen3-TTS Base 0.6B" in base["transcript_hint"]
        # Reference cleanup is VieNeu's own operation — not offered here.
        assert base["cleanup_hidden"] is True
        assert "không hỗ trợ khử nhiễu" in base["cleanup_note"]
        # Enrollment is refused without the transcript, with the reason.
        assert base["clone_disabled_without_transcript"] is True
        assert base["clone_reason"] == "Nhập văn bản của đoạn tham chiếu trước khi tạo giọng."
        assert base["clone_enabled_with_transcript"] is True
        assert base["add_voice_calls"] == [
            [
                "Giọng Base",
                str(tmp_path / "clone_group" / "ref.wav"),
                True,
                "xin chào thế giới",
            ]
        ]
        assert base["rows_after"] == ["Giọng Base"]
        assert base["row_profiles_after"] == ["Hồ sơ: Qwen3-TTS Base 0.6B"]

    @pytest.mark.slow
    def test_voice_library_catalog_search_and_clones(self, tmp_path) -> None:
        results = run_driver(tmp_path, ["voices_library"])
        # ── Giọng đọc library (Task 3.5 / AC-5) ────────────────────────────
        lib = results["voices_lib"]
        assert lib["library_visible"] is True
        assert lib["clone_hidden"] is True
        # All 25 presets (vieneu 3.8.6), grouped by region with featured picks first.
        assert sum(lib["catalog_sizes"].values()) == 25
        assert lib["group_order"] == ["Bắc", "Trung", "Nam"]
        assert lib["group_titles"] == ["Miền Bắc", "Miền Trung", "Miền Nam"]
        assert {k: len(v) for k, v in lib["groups"].items()} == lib["catalog_sizes"]
        assert lib["clones"] == ["my_clone"]
        assert lib["row_name"] == "Mai Anh"
        assert lib["row_persona"] == "Nữ · Miền Bắc · Tin tức"
        # Style chips are the catalog's own styles ("" = all).
        assert lib["style_keys"] == ["", "tự nhiên", "kể chuyện", "tin tức", "đọc truyện"]
        # Filters narrow the presets; empty groups drop out.
        assert lib["female"] == {
            "Bắc": ["Trúc Ly", "Mai Anh", "Ngọc Huyền", "Ngọc Linh", "Đoan Trang", "Quỳnh Anh"],
            "Trung": ["Ngọc Trân"],
            "Nam": ["Thùy Dung", "Thục Đoan", "Mỹ Duyên", "Kim Thanh"],
        }
        assert lib["female_genders"] == ["Nữ"]
        assert lib["female_clones"] == ["my_clone"]  # clones carry no persona
        assert lib["female_news"] == {"Bắc": ["Mai Anh"], "Nam": ["Thùy Dung"]}
        assert lib["reset_total"] == 25
        # Search narrows by name, with or without diacritics (featured first).
        expected_search = {"Bắc": ["Ngọc Huyền", "Ngọc Linh"], "Trung": ["Ngọc Trân"]}
        assert lib["search_accented"] == expected_search
        assert lib["search_plain"] == expected_search
        assert lib["search_clones"] is None  # no clone matches: section hidden
        assert lib["no_results_visible"] is True
        assert lib["cleared"] == ["", 25]
        assert lib["no_results_hidden"] is True
        # Task 6.3: focused typing debounces via voicesSearchDebounce (150 ms)
        # while clearing ("") updates searchText immediately.
        assert lib["debounce_found"] is True
        assert lib["debounce_interval"] == 150
        assert lib["debounce_search_focused"] is True
        assert lib["debounce_running_on_type"] is True
        assert lib["debounce_text_immediate"] == ""
        assert lib["debounce_text_after_timer"] == "Ngọc"
        assert lib["debounce_stopped_after_timer"] is True
        assert lib["debounce_text_immediate_clear"] == ""
        assert lib["debounce_stopped_on_clear"] is True
        # Audition per row, presets and clones alike.
        assert lib["audition_calls"] == ["Mai Anh"]
        assert lib["clone_audition_calls"] == ["my_clone"]
        # "Đặt làm mặc định" writes default_voice; the chosen row reads checked.
        assert lib["default_before"] == "adam_north"
        assert lib["default_after"] == "Ngọc Huyền"
        assert lib["default_checked"] is True
        assert lib["other_checked"] is False
        assert "Ngọc Huyền" in lib["default_summary"]
        assert lib["default_clone"] == "my_clone"
        # "Tạo giọng mới" → the clone view hosts the cloning flow.
        assert lib["create_view"] == ["voices", "clone"]
        assert lib["clone_shown"] is True
        assert lib["library_hidden"] is True
        assert lib["clone_names_missing"] == []
        assert lib["consent_visible"] is True
        assert lib["back_view"] == "library"
        assert lib["back_library"] is True
        # Task 3.6: one header row with the way back; privacy claim restored.
        assert lib["clone_headers"] == ["Sao chép giọng nói"]
        assert lib["back_in_header_row"] is True
        assert lib["privacy"][0] is True
        assert "100% riêng tư" in lib["privacy"][1]
        assert lib["privacy_after_consent"] is True
        # Pick mode (FR-3.3): "Đổi giọng…" → every row offers "Dùng giọng này".
        pick = lib["pick"]
        assert pick["view"] == ["voices", "library"]
        assert pick["banner"] is True
        assert pick["rows"] == 26  # 25 presets + my_clone
        assert pick["use_buttons"] == pick["rows"]
        assert pick["set_default_buttons"] == 0  # pick mode: one action per row
        assert pick["create_voice_before"] != "Mai Anh"
        assert pick["after_use"] == ["create", "Mai Anh", "Mai Anh"]
        assert pick["default_untouched"] == "my_clone"
        assert pick["plain_use_buttons"] == 0
        assert pick["plain_banner"] is False
        assert pick["plain_set_default_buttons"] == 26
        assert pick["current_checked"] is True
        assert pick["after_cancel"] == ["create", "Mai Anh"]
        assert pick["cancel_cleared"] is True
        # Qwen CustomVoice: its own pinned speakers, no VieNeu-only controls.
        custom = lib["custom"]
        assert custom["groups"] == {"presets": ["Vivian", "Ryan"]}
        assert custom["titles"] == ["Người nói cố định"]
        assert custom["gender_filter_visible"] is False
        assert custom["set_default_buttons"] == 0
        assert custom["default_note_visible"] is True
        assert "Qwen3-TTS CustomVoice 0.6B" in custom["default_note"]
        assert custom["clones"] is None
        assert custom["create_enabled"] is False
        assert custom["audition"] == ["Ryan"]
        # Qwen Base: only its enrolled clones (none → the reason).
        assert lib["base_empty"] == {"groups": {}, "empty_visible": True, "clones": None}
        # The reason points at where a clone is made now (Task 3.6).
        assert "Giọng đọc → Tạo giọng mới" in lib["base_empty_reason"]
        assert "tab Sao chép" not in lib["base_empty_reason"]
        assert lib["base_clone"] == {"groups": {}, "empty_hidden": True, "clones": ["clone_1"]}

    @pytest.mark.slow
    def test_studio_surface_contract_and_bindings(self, tmp_path) -> None:
        results = run_driver(tmp_path, ["studio_load"])
        # ── Studio ─────────────────────────────────────────────────────────
        result = results["studio_load"]
        # Contract: every named element exists under the studioTab subtree.
        assert result["missing"] == []
        # One Studio entry per feeder page: the create page's ONE dock
        # (compose + document modes share it, FR-3.2) and the audiobook.
        assert result["feeder_buttons"] == 2
        assert result["feeder_labels"] == ["Mở trong Studio"] * 2
        # Empty-state guide cards: four (Compose, Document, Subtitles, Audiobook),
        # equal width, on one row, 2x2, or stacked one per row.
        assert result["guide_cards"] == 4
        assert result["guide_rows"] in (1, 2, 4)
        assert len(result["guide_widths"]) == 1
        # Closed project: editing surface hidden until openInStudio lands.
        assert result["content_visible_before"] is False
        assert result["opened"] is True
        assert result["open_calls"] == [["text", "hello"]]
        assert [c["id"] for c in result["clips"]] == ["c0", "c1"]
        assert [c["label"] for c in result["clips"]] == ["1", "2"]
        assert result["clips"][0]["text"] == "hello"
        assert result["clips"][0]["duration_str"] == "1.0s"
        # Phase 6 Task 6.3: each row names the engine that produced its audio;
        # a clip with no recorded identity reads as VieNeu (the legacy rule)
        # and carries no language chip.
        assert result["clip_profiles"] == [
            "Hồ sơ: VieNeu-TTS v3 Turbo",
            "Hồ sơ: VieNeu-TTS (bản cũ)",
        ]
        assert result["clip_languages"] == ["Ngôn ngữ: vi"]
        # The engine-mismatch offer is hidden until a re-synthesis is refused,
        # then names the required profile and performs the switch.
        assert result["regen_banner_hidden"] is True
        assert result["regen_banner_visible"] is True
        assert "Qwen3-TTS Base 0.6B" in result["regen_banner_text"]
        assert result["regen_switch_text"] == "Chuyển sang Qwen3-TTS Base 0.6B"
        assert result["regen_switch_calls"] == [True]
        assert result["regen_banner_hidden_after"] is True
        assert result["envelope_len"] == 160
        assert result["content_visible_after"] is True
        assert result["waveform_len"] == 160
        # Wiring: preview + staged gain + one apply + first-row regen reach
        # the controller. A slider drag stages (never pushes) — FR-4.3.
        assert result["preview_enabled"] is True
        assert result["preview_calls"] == 1
        assert result["gain_calls"] == []
        assert result["stage_gain_calls"] == [1.5]
        assert result["apply_text"] == "Áp dụng 1 thay đổi"
        assert result["apply_calls"] == 1
        assert result["restored_controls"] == {
            "studioGainSlider": 3.0,
            "studioSpeedSlider": 1.25,
            "studioGapSlider": 900.0,
            "studioFadeInSlider": 350.0,
            "studioFadeOutSlider": 150.0,
        }
        assert result["controls_after_speed_undo"] == {
            "studioGainSlider": 3.0,
            "studioSpeedSlider": 1.0,
        }
        assert result["regen_buttons"] == 2
        assert result["regen_calls"] == [["c0", "adam_north"]]
        assert result["open_calls_after_cta"] == [["text", "hello"], ["text", ""]]
        # ── Redesign contract (epic VieNeuTTSApp-3cl) ──────────────────────
        # The pinned dock, range toolbar, per-clip delete, clickable history
        # chips, quick export and the four transport keys all exist.
        assert result["missing_new"] == []
        # Keys are live on this tab; nothing is playing yet, so Escape is not.
        assert result["shortcut_enabled"] == {
            "studioShortcutPlay": True,
            "studioShortcutStop": False,
        }
        # A clip audition describes the CLIP — its own length, its own
        # envelope, and a target label that names the row.
        assert result["clip_play_buttons"] == 2
        assert result["clip_preview_calls"] == ["c1"]
        assert result["audition_id"] == "c1"
        assert result["audition_duration_ms"] == 1000
        assert result["audition_envelope_first"] == 0.25
        assert result["audition_target_text"] == "Đoạn #2"
        # Stopping falls back to describing the whole mix.
        assert result["audition_after_stop"] == ""
        assert result["audition_envelope_after_stop"] == 0.5
        assert result["audition_target_after_stop"] == "Toàn bộ dự án"
        # Range selection: fractions become milliseconds on the 2000 ms mix,
        # and committing the range clears it so it cannot be applied twice.
        assert result["selection_hidden_initially"] is True
        assert result["selection_bar_visible"] is True
        assert result["selection_label"] == "Vùng chọn: 0:01 – 0:02"
        assert result["trim_range_calls"] == [[500, 1500]]
        assert result["selection_bar_after_trim"] is False
        assert result["cut_range_calls"] == [[0, 1000]]
        # Per-clip delete, and a history chip that drops every later step.
        assert result["delete_buttons"] == 2
        assert result["delete_calls"] == ["c0"]
        assert result["op_chips"] == 1
        assert result["clip_rows_before_op"] >= 1
        assert result["clip_rows_survive_op"] is True
        assert result["clip_rows_survive_regen"] is True
        assert result["last_op_tooltip"] == "Hoàn tác: Chuẩn hóa"
        assert result["revert_calls"] == [-1]


class TestSettingsTabSmoke:
    @pytest.mark.slow
    def test_qwen_install_cards_and_variant_picker(self, tmp_path) -> None:
        """Task 6.1's Qwen install cards and Task 5.2's variant picker.

        One subprocess for both scenarios (one QGuiApplication per process):
        the variant picker re-publishes the same install cards, so both read
        the same fake profile state.
        """
        results = run_driver(
            tmp_path,
            ["settings_qwen_states", "settings_qwen_variants"],
        )

        qwen = results["settings_qwen_states"]
        result = qwen["device"]
        assert result["all_present"] is True
        assert result["chip_count"] == 4
        assert result["auto_enabled"] is True
        assert result["cpu_enabled"] is True
        # Unsupported choices are shown WITH the platform's reason.
        assert result["cuda_enabled"] is False
        assert "NVIDIA" in result["cuda_reason"]
        assert result["mps_enabled"] is False
        assert "không có runtime Qwen" in result["mps_reason"]
        assert result["resolved_text"] == "Sẽ chạy trên: CPU"
        assert result["unsupported_visible"] is True
        assert "CUDA (NVIDIA):" in result["unsupported_text"]
        # NFR: CPU slowness is stated before any download.
        assert result["cpu_guidance_visible"] is True
        assert result["model_cpu_guidance_visible"] is True
        assert result["select_calls"] == ["cpu"]
        assert result["refresh_calls"] == 1

        result = qwen["runtime_idle"]
        assert result["install_visible"] is True
        assert result["install_enabled"] is True
        assert result["cancel_hidden"] is True
        assert result["repair_hidden"] is True
        assert result["remove_hidden"] is True
        assert result["variant_text"] == "Linux x64 · CUDA"
        # Storage is stated before the download starts.
        assert "2.0 GB" in result["storage_text"]
        assert "655 MB" in result["shared_text"]
        # The path is native (backslashes on Windows), so compare its parts.
        assert Path(result["path_text"]).parts[-2:] == ("qwen", "models")
        # The offline-bundle hint (a supported host) and the runtime card's
        # folder shortcut are part of the same install surface.
        assert result["import_hint_visible"] is True
        assert "ngoại tuyến" in result["import_hint_text"]
        assert qwen["runtime_open_dir_calls"] == ["runtime"]
        assert result["install_calls"] == 1

        result = qwen["runtime_downloading"]
        assert result["cancel_visible"] is True
        assert result["progress_visible"] is True
        assert result["progress_value"] == pytest.approx(0.42)
        assert "488 MB" in result["storage_text"]
        assert result["install_hidden"] is True
        assert result["cancel_calls"] == 1

        result = qwen["runtime_ready"]
        assert result["remove_visible"] is True
        assert result["verify_visible"] is True
        assert result["verify_result_hidden"] is True
        assert result["verify_calls"] == 1
        assert result["verify_result_visible"] is True
        assert "model.gguf" in result["verify_result_text"]
        assert "đã sẵn sàng" in result["status_text"]
        assert "2.0 GB" in result["storage_text"]
        assert result["confirm_visible"] is True
        assert result["remove_calls_before_confirm"] == 0
        assert result["remove_calls"] == 1

        result = qwen["runtime_failed"]
        assert result["repair_visible"] is True
        assert result["notice_visible"] is True
        assert result["error_text"] == "install metadata is corrupt"
        assert result["repair_calls"] == 1

        result = qwen["runtime_unsupported"]
        assert result["install_hidden"] is True
        assert result["notice_visible"] is True
        assert result["error_text"] == "unsupported platform"
        assert result["cpu_guidance_hidden"] is True  # no CPU warning with no runtime

        result = qwen["models_idle"]
        assert result["row_count"] == 2  # both checkpoints, always listed
        # The row renders the manifest label and its state word (the pill's
        # inner label is a named contract: qwenModelStateLabel_<key>).
        assert result["label_text"] == "Qwen3-TTS Base 0.6B"
        assert result["state_text"] == "Chưa cài đặt"
        assert result["install_visible"] is True
        assert result["repair_hidden"] is True
        assert result["remove_hidden"] is True
        assert result["cancel_hidden"] is True
        assert result["active_hidden"] is True  # VieNeu is the active engine
        assert "Cần tải 2.3 GB" in result["storage_text"]
        assert result["install_calls"] == [["install", "base"]]

        result = qwen["models_downloading"]
        assert result["state_text"] == "Đang tải"
        assert result["cancel_visible"] is True
        assert result["progress_visible"] is True
        assert result["progress_before"] == pytest.approx(0.5)
        assert result["progress_after"] == pytest.approx(0.85)
        assert result["cancel_ptr_stable"] is True
        # One shared install lane: the other row cannot start a download.
        assert result["other_install_disabled"] is True
        assert result["cancel_calls"] == [["install", "base"], ["cancel", "base"]]

        result = qwen["models_ready"]
        assert result["state_text"] == "Sẵn sàng"
        assert result["remove_visible"] is True
        assert result["active_visible"] is True
        assert "Đã cài 2.3 GB" in result["storage_text"]
        assert result["confirm_visible"] is True
        assert result["removed_before_confirm"] is False
        assert result["remove_calls"][-1] == ["remove", "base"]

        result = qwen["models_failed"]
        assert result["state_text"] == "Cần chú ý"
        assert result["repair_visible"] is True
        assert result["error_text"] == "install metadata is corrupt"
        assert result["repair_calls"][-1] == ["repair", "base"]

        # Offline packs go through the QML seams (the dialogs stay closed). The
        # driver runs each scenario in its own workspace under the tmp root.
        pack = str(tmp_path / "settings_qwen_states" / "qwen-pack")
        assert qwen["imports"] == [["runtime", "", pack], ["model", "base", pack]]
        assert qwen["import_buttons_enabled"] == [True, True]
        # Both folder shortcuts reach their own controller slot — the runtime
        # card's click (recorded above) came first.
        assert qwen["open_dir_calls"] == ["runtime", "models"]
        assert qwen["asr_controls"] == {
            "language_combo": 1,
            "device_combo": 1,
            "threads_field": 1,
            "runtime_download_btn": 1,
            "runtime_remove_btn": 1,
            "progress_bar": 1,
            "percent_label": 1,
        }

        # ── Variant picker + variant-aware install cards (Task 5.2) ────────
        variant = results["settings_qwen_variants"]
        # Nothing to pick under VieNeu: the control collapses with the Qwen
        # surface instead of offering a format an in-process engine lacks.
        assert variant["vieneu_picker_hidden"] is True

        # The Qwen family's DEFAULT format is GGUF: a profile switch lands on
        # the native engine at Q8_0 — the balanced format — and no official
        # cost notice is on screen.
        default = variant["default"]
        assert default["picker_visible"] is True
        assert default["gguf_active"] is True
        assert default["official_active"] is False
        assert default["quant_row_visible"] is True
        assert default["q8_active"] is True
        assert "qwentts.cpp" in default["engine_text"]
        assert "Q8_0" in default["device_label"]
        assert default["gguf_chip_text"] == "GGUF (khuyến nghị)"
        assert default["notice_visible"] is False
        assert default["metal_present"] is True
        assert default["mps_absent"] is True

        official = variant["official"]
        assert official["official_active"] is True
        assert official["gguf_active"] is False
        # Quantization is GGUF-only — under official weights no such control
        # exists (never a silently ignored choice).
        assert official["quant_row_visible"] is False
        # The compatible-engine readout is declarative, not editable.
        assert "PyTorch" in official["engine_text"]
        assert "qwentts" not in official["engine_text"]
        # The shared picker's device line names the armed variant too.
        assert "PyTorch" in official["device_label"]
        assert "qwentts" not in official["device_label"]
        assert official["mps_present"] is True
        assert official["metal_absent"] is True
        # The heavy path states its own cost where the choice is made: the
        # full weights need a multi-GB runtime plus ~2.5 GB per profile and
        # run slower than GGUF, so the notice is on screen for official and
        # names GGUF as the default.
        assert official["notice_visible"] is True
        assert official["notice_title"] == "Trọng lượng đầy đủ tốn tài nguyên hơn GGUF"
        assert "2,5 GB" in official["notice_text"]
        assert "GGUF (mặc định)" in official["notice_text"]

        assert variant["variant_calls_gguf"] == [["official", ""], ["gguf", ""]]
        gguf = variant["gguf"]
        assert gguf["quant_row_visible"] is True
        # Q8_0 is the default quantization on the first GGUF selection.
        assert gguf["q8_active"] is True
        assert gguf["q4_active"] is False
        assert "qwentts.cpp" in gguf["engine_text"]
        # The native backend's device vocabulary — Metal, never MPS — and the
        # device line names the armed GGUF variant + engine.
        assert "qwentts.cpp" in gguf["device_label"]
        assert "Q8_0" in gguf["device_label"]
        assert gguf["mps_absent"] is True
        assert gguf["metal_present"] is True
        # GGUF needs no cost warning — the notice is gone.
        assert gguf["notice_visible"] is False
        # The runtime card names the cell actually targeted.
        assert gguf["runtime_variant"] == "Linux x64 · CPU"
        # The full per-variant matrix lists, and the shared codec is stated
        # truthfully (not as a PyTorch wheel/tokenizer tree).
        assert gguf["row_keys"] == [
            "qwenModelRow_base-Q4_K_M",
            "qwenModelRow_base-Q8_0",
            "qwenModelRow_customvoice-Q4_K_M",
            "qwenModelRow_customvoice-Q8_0",
        ]
        assert gguf["selected_badges"] == 2  # both profiles at the armed quant
        assert "codec" in gguf["shared_text"].lower()
        assert Path(gguf["path_text"]).parts[-2:] == ("qwen", "gguf-models")
        # The offline-pack hint must never describe a wheel bundle under GGUF.
        assert "wheel" not in gguf["import_hint"].lower()

        # Quantization switches stay inside GGUF and arm the other chip.
        assert variant["variant_calls_q4"] == ["gguf", "Q4_K_M"]
        assert variant["q4_active"] is True
        # A row install addresses its exact variant key — never the selection.
        assert variant["variant_install_call"] == ["install", "base-Q4_K_M"]

        # Busy gating: the whole selection surface is disabled while a job runs.
        assert variant["busy_disabled"] is True

        # Compact width: nothing clips, the armed chip stays usable and
        # focusable (keyboard navigation reaches the picker controls).
        assert variant["compact"]["picker_visible"] is True
        assert variant["compact"]["q4_chip_enabled"] is True
        assert variant["compact"]["chip_takes_focus"] is True
        assert "qwentts.cpp" in variant["compact"]["engine_text"]

        # English renders the spec wording, live — no restart.
        english = variant["english"]
        assert english["official_chip_text"] == "Official full weights"
        assert english["gguf_chip_text"] == "GGUF (recommended)"
        assert "qwentts.cpp" in english["engine_text"]
        assert english["quant_row_visible"] is True
        # The official cost notice is translated too (it is off screen here —
        # GGUF is armed — but its text must never fall back to Vietnamese).
        assert english["notice_title"] == "Full weights cost more than GGUF"
        assert "2.5 GB" in english["notice_text"]
        assert "slower than GGUF" in english["notice_text"]
        assert english["notice_visible"] is False

        back = variant["official_again"]
        assert back["variant_calls"] == [
            ["official", ""],
            ["gguf", ""],
            ["gguf", "Q4_K_M"],
            ["official", ""],
        ]
        assert back["quant_row_visible"] is False
        assert "PyTorch" in back["engine_text"]
        assert "PyTorch" in back["device_label"]
        assert "qwentts" not in back["device_label"]
        assert back["mps_present"] is True
        assert back["metal_absent"] is True
        assert back["row_keys"] == ["qwenModelRow_base", "qwenModelRow_customvoice"]

    @pytest.mark.slow
    def test_synthesis_surfaces_bound_to_active_profile(self, tmp_path) -> None:
        # The capability table is the only source of truth here — the fake
        # republishes its catalogs exactly as the real controller does.
        results = run_driver(tmp_path, ["surface_profile_bindings"])
        # ── Synthesis surfaces bound to the active profile ─────────────────
        # The Text tab's picker and language control are read through every
        # profile state (VieNeu with and without a chosen language, Qwen
        # CustomVoice ready and un-installed, Qwen Base before and after its
        # first enrollment), then the paragraph bar, the audiobook card and the
        # subtitle studio are asserted to bind the same seam. The capability
        # table is the only source of truth here — the fake republishes its
        # catalogs exactly as the real controller does.
        result = results["surface_profile_bindings"]

        # VieNeu with no language chosen (the real startup state): the engine
        # takes no language argument, so there is no control to offer — the
        # note says why. Its own catalog is untouched and Generate can start.
        unset = result["vieneu_unset"]
        assert unset["flat_ids"] == ["", "adam_north", "eva_north", "", "my_clone"]
        assert unset["selected_voice"] == "adam_north"
        assert unset["effective_voice"] == "adam_north"
        assert unset["picker_enabled"] is True
        assert unset["language_visible"] is False
        assert unset["language_note"] == "Engine này không nhận tham số ngôn ngữ."
        assert unset["generate_enabled"] is True
        assert unset["generate_reason"] == ""
        # VieNeu owns the inline tag vocabulary, so its chips are the ones the
        # Text tab offers — with no replacement note.
        assert unset["emotion_visible"] is True
        assert unset["emotion_note"] == ""

        # An explicit choice puts the control back, with the profile's own
        # declared list (native names) and its resolved code selected.
        chosen = result["vieneu_chosen"]
        assert chosen["language_visible"] is True
        assert chosen["language_labels"] == ["Tiếng Việt", "English"]
        assert chosen["language_index"] == 0
        assert "VieNeu-TTS v3 Turbo" in chosen["language_note"]

        # Qwen CustomVoice (installed): the pinned speakers replace the VieNeu
        # catalog, the stale VieNeu selection is dropped for the first speaker,
        # and the language control appears with the profile's own default.
        presets = result["qwen_presets"]
        assert presets["flat_ids"] == ["", "Vivian", "Ryan", "Sohee"]
        assert presets["flat_labels"] == ["▸ Người nói cố định", "— Vivian", "— Ryan", "— Sohee"]
        assert presets["selected_voice"] == "Vivian"  # not "adam_north"
        assert presets["effective_voice"] == "Vivian"
        # The pinned speaker's native language rides in the picker's own chip.
        assert presets["voice_info"]["name"] == "Vivian"
        assert presets["voice_info"]["region"] == "Chinese"
        assert presets["language_visible"] is True
        assert presets["language_labels"] == ["Auto", "中文", "日本語"]
        assert presets["language_index"] == 0  # auto is the profile default
        assert "tự nhận diện" in presets["language_note"]
        assert presets["generate_enabled"] is True
        # A Qwen profile reads text literally, so the VieNeu tag chips are gone
        # and the capability reason takes their place.
        assert presets["emotion_visible"] is False
        assert "Qwen3-TTS CustomVoice 0.6B" in presets["emotion_note"]
        assert "thẻ biểu cảm" in presets["emotion_note"]

        # The same profile before its install lands: the primary action is
        # disabled with the install reason instead of failing on click, and the
        # language control stays available (it is a profile choice, not a
        # readiness one).
        not_installed = result["qwen_not_installed"]
        assert not_installed["generate_enabled"] is False
        assert "Cài đặt" in not_installed["generate_reason"]
        assert not_installed["language_visible"] is True

        # Base before its first enrollment: nothing to pick, so the picker
        # states why and Generate is disabled for the same reason.
        empty = result["base_empty"]
        assert empty["flat_ids"] == []
        assert empty["picker_enabled"] is False
        assert empty["selected_voice"] == ""
        assert "giọng đã sao chép" in empty["trigger_text"]
        assert empty["generate_enabled"] is False
        assert empty["generate_reason"] == empty["trigger_text"]
        # Base's expression comes from the reference clip, not from tags.
        assert empty["emotion_visible"] is False
        assert "đoạn âm thanh mẫu" in empty["emotion_note"]

        # Base with an enrolled clone: it becomes the only compatible voice and
        # the batch run is re-seeded with it (the batch controller's own
        # fallback is the VieNeu-scoped default voice).
        clone = result["base_clone"]
        assert clone["flat_ids"] == ["", "clone_1"]
        assert clone["flat_labels"] == ["▸ Giọng đã sao chép", "— Giọng của tôi"]
        assert clone["selected_voice"] == "clone_1"
        assert clone["effective_voice"] == "clone_1"
        assert clone["picker_enabled"] is True
        assert clone["generate_enabled"] is True
        assert clone["batch_voice"] == "clone_1"

        # Back to VieNeu: the clone is gone from the catalog and the selection
        # returns to that profile's own default voice.
        back = result["back_to_vieneu"]
        assert back["flat_ids"] == ["", "adam_north", "eva_north", "", "my_clone"]
        assert back["selected_voice"] == "adam_north"
        assert back["effective_voice"] == "adam_north"
        assert back["batch_voice"] == "adam_north"
        assert back["emotion_visible"] is True
        assert back["emotion_note"] == ""

        # The other three surfaces bind the same seam.
        other = result["other_surfaces"]
        assert other["book_card_visible"] is True
        assert other["para_language_present"] is True
        assert other["subtitle_language_present"] is True
        assert other["audiobook_language_present"] is True
        # VieNeu with "vi" in effect → control on; the same instance follows the
        # profile back to a language the engine does not take.
        assert other["para_language_visible"] is True
        assert "VieNeu-TTS v3 Turbo" in other["para_note"]
        assert other["subtitle_takes_language"] is True
        assert other["audiobook_language_visible"] is True
        assert "VieNeu-TTS v3 Turbo" in other["audiobook_note"]
        # The audiobook's render voice rides the shared picker, so a batch is
        # never queued on a leftover voice from another engine.
        assert other["audiobook_render_voice"] == "adam_north"
        assert other["audiobook_render_enabled"] is True
        assert other["para_language_visible_qwen"] is True
        assert "tự nhận diện" in other["para_note_qwen"]
        # A Qwen profile without its install disables the batch render with the
        # install reason — on the audiobook surface too.
        assert other["audiobook_render_enabled_blocked"] is False
        assert "Cài đặt" in other["audiobook_render_reason"]

        # The Settings audio card's VieNeu-only controls are engine-scoped: a
        # Qwen profile offers no default voice (nor writes one into the
        # app-wide setting — the value would name a voice VieNeu cannot serve)
        # and its temperature field reads as unavailable, because the pinned
        # 0.6B host samples with its own fixed settings.
        qwen_settings = result["settings_qwen"]
        # The default-voice row is read-only (FR-3.6): under Qwen it names no
        # VieNeu voice, says why, and still links to Giọng đọc.
        assert qwen_settings["default_value_visible"] is False
        assert qwen_settings["default_link_enabled"] is True
        assert "VieNeu-TTS" in qwen_settings["default_note"]
        assert qwen_settings["temperature_enabled"] is False
        assert "VieNeu-TTS" in qwen_settings["temperature_note"]
        assert qwen_settings["default_voice"] == "adam_north"

        # Back on VieNeu both controls return with their own copy (no reason)
        # and the row names the default voice again.
        vieneu_settings = result["settings_vieneu"]
        assert vieneu_settings["default_value_visible"] is True
        assert vieneu_settings["default_note"] == "Giọng được tự động chọn khi mở ứng dụng"
        assert vieneu_settings["temperature_enabled"] is True
        assert "0.6" in vieneu_settings["temperature_note"]
        assert "VieNeu-TTS" not in vieneu_settings["temperature_note"]

    @pytest.mark.slow
    def test_qwen_setup_dialog_for_unready_explicit_selection(self, tmp_path) -> None:
        results = run_driver(tmp_path, ["settings_qwen_setup"])
        result = results["settings_qwen_setup"]

        assert result["startup"]["dialog_present"] is True
        assert result["startup"]["dialog_open"] is False
        assert result["startup"]["continue_visible"] is False

        checking = result["checking"]
        assert checking["dialog_open"] is False
        assert checking["switch_calls"] == ["qwen_custom_0_6b"]
        assert checking["active_profile"] == "qwen_custom_0_6b"

        settled = result["settled"]
        assert settled["dialog_open"] is True
        assert settled["active_profile"] == "qwen_custom_0_6b"
        assert settled["setup_rows"] == ["qwenSetupModelRow_customvoice-Q8_0"]
        assert settled["settings_rows"] == [
            "qwenModelRow_base-Q4_K_M",
            "qwenModelRow_base-Q8_0",
            "qwenModelRow_customvoice-Q4_K_M",
            "qwenModelRow_customvoice-Q8_0",
        ]
        assert settled["runtime_install_visible"] is True
        assert settled["model_install_visible"] is True
        assert settled["runtime_install_calls"] == 1
        assert settled["model_install_calls"] == [["install", "customvoice-Q8_0"]]
        assert settled["model_subtitle"] == (
            "Chỉ mô hình đang chọn được hiển thị và cài đặt tại đây."
        )
        assert settled["profile_text"] == "Hồ sơ: Qwen3-TTS CustomVoice 0.6B"
        assert settled["finish_enabled"] is False

        closed = result["closed"]
        assert closed["dialog_open"] is False
        assert closed["active_profile"] == "qwen_custom_0_6b"
        assert closed["continue_visible"] is True

        assert result["reopened"]["dialog_open"] is True

        ready = result["ready"]
        assert ready["dialog_open"] is True
        assert ready["finish_enabled"] is True
        finished = result["finished"]
        assert finished["dialog_open"] is False
        assert finished["continue_visible"] is False

        back = result["back_to_vieneu"]
        assert back["dialog_open"] is False
        assert back["continue_visible"] is False
        reselect = result["ready_reselect"]
        assert reselect["dialog_open"] is False
        assert reselect["active_profile"] == "qwen_custom_0_6b"
        assert reselect["continue_visible"] is False
        assert reselect["switch_calls"][-1] == "qwen_custom_0_6b"

    @pytest.mark.slow
    def test_qwen_setup_uses_ready_same_profile_quantization(self, tmp_path) -> None:
        results = run_driver(tmp_path, ["settings_qwen_setup_fallback"])
        result = results["settings_qwen_setup_fallback"]

        custom = result["custom"]
        assert custom["variant_calls"] == [["gguf", "Q4_K_M"]]
        assert custom["quantization"] == "Q4_K_M"
        assert custom["dialog_open"] is False

        custom_ready = result["custom_ready"]
        assert custom_ready["dialog_open"] is False
        assert custom_ready["continue_visible"] is False

        base = result["base"]
        assert base["variant_calls"] == []
        assert base["quantization"] == "Q8_0"
        assert base["dialog_open"] is True

    @pytest.mark.slow
    def test_manual_qwen_setup_disarms_automatic_fallback(self, tmp_path) -> None:
        results = run_driver(tmp_path, ["settings_qwen_setup_manual_open"])
        result = results["settings_qwen_setup_manual_open"]

        assert result["manual_open"]["dialog_open"] is True
        assert result["chip"]["variant_calls"] == [["gguf", "Q4_K_M"]]
        settled = result["settled"]
        assert settled["dialog_open"] is True
        assert settled["quantization"] == "Q4_K_M"
        assert settled["variant_calls"] == [["gguf", "Q4_K_M"]]

    @pytest.mark.slow
    @pytest.mark.slow
    def test_settings_load_states_cuda_and_engine_writes(self, tmp_path) -> None:
        # settings_group: the load contract, the update/CUDA state rows and
        # every engine-affecting write on ONE window; each keeps its key.
        results = run_driver(tmp_path, ["settings_group"])
        result = results["settings_load"]
        assert result["all_present"] is True
        # Detector readout (model-free) repeats on the settings tab (FR-3.5).
        assert result["detected_note"] == "SMOKE NOTE"
        # FR-4.2: the page opens on Chung, and every "Nâng cao" row of the
        # Engine section starts collapsed (no CUDA state needs one yet).
        assert result["default_section"] == "general"
        assert result["advanced_collapsed"] == {
            "precisionDisclosureToggle": True,
            "cudaRuntimeToggle": True,
            "cudaRuntimeDetailsToggle": True,
            "qwenDeviceToggle": True,
        }
        assert result["precision_hidden_collapsed"] is True

        updates = results["settings_update_states"]
        result = updates["available"]
        assert result["banner_visible"] is True
        assert result["download_visible"] is True
        assert result["release_visible"] is True
        assert result["error_hidden"] is True
        assert result["toggle_visible"] is True
        assert result["other_count_after_expand"] == 1
        assert result["other_names"] == ["VieNeuTTS-0.2.0-windows-x64.zip"]
        assert result["check_calls"] == 1
        assert result["support_visible"] is True
        assert result["support_url"] == "https://ko-fi.com/ares9x"

        result = updates["error"]
        assert result["error_visible"] is True
        assert result["banner_hidden"] is True
        assert result["download_hidden"] is True

        cuda = results["settings_cuda_states"]
        # Collapsed at rest: the header still states the runtime's state.
        assert cuda["idle_collapsed"] == {
            "expanded": False,
            "install_hidden": True,
            "value_text": "Chưa cài đặt",
        }
        result = cuda["idle"]
        assert result["all_present"] is True
        assert result["card_visible"] is True
        assert result["install_visible"] is True
        assert result["install_enabled"] is True
        assert result["cancel_hidden"] is True
        assert result["retry_hidden"] is True
        assert result["remove_hidden"] is True
        assert result["local_summary"] == "Chưa quét runtime CUDA cục bộ."

        result = cuda["unsupported"]
        assert result["card_visible"] is True
        assert result["install_hidden"] is True
        assert result["cancel_hidden"] is True
        assert result["retry_hidden"] is True
        assert result["remove_hidden"] is True
        assert result["error_visible"] is True
        assert result["error_text"] == "unsupported platform"

        result = cuda["driver_unavailable"]
        assert result["install_visible"] is True
        assert result["install_enabled"] is False
        assert result["install_disabled_reason"] != ""
        assert result["notice_visible"] is True
        assert result["guide_visible"] is True
        assert result["guide_download_visible"] is True
        # The re-check action is the only in-session recovery from a failed
        # or timed-out driver probe (the install button is disabled).
        assert result["recheck_visible"] is True
        assert result["recheck_text"] == "Kiểm tra lại driver"
        # v0.1.14 rules: an unusable driver auto-expands both CUDA rows, and a
        # manual collapse sticks while the state is unchanged.
        assert result["runtime_auto_expanded"] is True
        assert result["details_auto_expanded"] is True
        assert result["manual_collapse_sticks"] is True
        assert result["refresh_calls"] == 1
        assert result["discover_calls"] == 1

        result = cuda["downloading"]
        assert result["cancel_visible"] is True
        assert result["progress_visible"] is True
        assert result["progress_value"] == pytest.approx(0.5)
        # formatBytes on both sides now (the raw count rendered multi-GB
        # installs as an unreadable digit string).
        assert "512 B" in result["storage_text"]
        assert "1.0 KB" in result["storage_text"]
        assert result["cancel_calls"] == 1

        result = cuda["ready"]
        assert result["remove_visible"] is True
        assert result["restart_visible"] is True
        # A multi-GB remove is gated behind a confirm dialog: the click alone
        # must not delete anything.
        assert result["confirm_visible"] is True
        assert result["remove_calls_before_confirm"] == 0
        assert result["remove_calls"] == 1

        result = cuda["failed_and_local"]
        assert result["retry_visible"] is True
        assert result["error_text"] == "checksum mismatch"
        assert result["install_calls_after_retry"] == 1
        assert "2" in result["local_summary"]
        assert result["discover_calls"] == 1

        writes = results["settings_engine_affecting_writes"]
        result = writes["model_repo"]
        # Empty field + official-repo placeholder at load (empty = default).
        assert result["initial_text"] == ""
        assert "VieNeu-TTS" in str(result["placeholder"])
        # editingFinished commits to the controller seam (QML never persists
        # per keystroke); no engine → applies on the next engine build.
        assert result["repo_after_commit"] == "someone/vieneu-tts-custom"
        # With an engine live the write retires it on the spot instead of
        # flagging a restart (FR-3.5, AC-4).
        assert result["repo_after_second_commit"] == "other-team/vieneu-tts-v4"
        assert result["engine_retired_with_engine"] is True
        # Blank → back to the official default repo.
        assert result["repo_after_blank"] == ""
        result = writes["engine"]
        assert result["backend_after"] == "torch"
        # Once an engine is live, an engine-affecting write retires it on the
        # spot — the next submission rebuilds under the new value (FR-3.5, AC-4).
        assert result["precision_after"] == "fp32"
        assert result["engine_retired_with_engine"] is True

    @pytest.mark.slow
    def test_settings_theme_language_output_and_delegates(self, tmp_path) -> None:
        # settings_ui_group: theme, language, output dir, the control/combo
        # delegates, the profile card and the section nav on ONE window —
        # split from settings_group so both halves run as parallel items.
        results = run_driver(tmp_path, ["settings_ui_group"])
        result = results["settings_theme"]
        assert result["pref_before"] == "system"
        assert result["bridge_pref_after"] == "light"
        # The controller mirrors the same settings.json field (its seam).
        assert result["controller_theme_after"] == "light"
        # Live switch: the bridge re-resolves the effective theme.
        assert result["effective_after"] == "light"
        # AppSegmented contract (FR-1.6): currentValue/currentIndex mirror the
        # bridge, each segment is a >=44 px radio button named by its label,
        # arrows move + activate (wrapping), programmatic writes stay silent.
        assert result["current_before"] == "system"
        assert result["index_before"] == 0
        assert {v: seg["text"] for v, seg in result["segments"].items()} == {
            "system": "Hệ thống",
            "light": "Sáng",
            "dark": "Tối",
        }
        for value, seg in result["segments"].items():
            assert seg["height"] >= 44 and seg["width"] >= 44, (value, seg)
            assert seg["accessible"] == [seg["text"], "RadioButton"], (value, seg)
        assert result["current_after_click"] == "light"
        assert result["pref_after_right"] == "dark"
        assert result["controller_after_right"] == "dark"
        assert result["focus_after_right"] is True
        assert result["pref_after_wrap"] == "system"
        assert result["pref_after_left"] == "light"
        assert result["controller_after_left"] == "light"
        assert result["current_after_programmatic"] == "dark"
        assert result["controller_after_programmatic"] == "light"

        result = results["settings_language"]
        # The restart banner is gone — language applies instantly.
        assert result["banner_absent"] is True
        assert result["language_before"] == "system"
        assert result["language_after"] == "en"
        assert result["live_english_label"] is True
        assert result["nav_after"] == "Create voice"
        assert result["language_back"] == "vi"
        assert result["live_vietnamese_label"] is True
        assert result["nav_back"] == "Tạo giọng đọc"

        result = results["settings_output"]
        assert result["invoked"] is True
        assert result["output_dir_after"].endswith("exports")
        assert result["label_after"].endswith("exports")
        assert result["reset_visible"] is True
        assert result["output_dir_after_reset"] == ""

        result = results["settings_control_delegates"]
        assert result["temp_before"] == 0.8
        assert abs(result["temp_after"] - 1.2) < 1e-9
        # SpinBox display text (the `text` property is write-only from C++).
        # DisplayText renders via QLocale: the decimal separator follows the
        # HOST system locale (vi_VN → comma), not LANG — normalize before
        # comparing so this stays machine-independent like the rest of the
        # suite.
        spin_text = str(result["spin_text"]).replace(",", ".")
        assert spin_text == "1.20"
        assert abs(result["speed_before"] - 1.0) < 1e-9
        assert abs(result["speed_after"] - 1.5) < 1e-9
        assert abs(result["silence_p_before"] - 0.15) < 1e-9
        assert abs(result["silence_p_after"] - 0.35) < 1e-9
        # Same engine, next delegate: the default-voice combo.
        assert result["default_picker_gone"] is True
        assert result["default_value"] == "Adam"
        assert result["default_link"] == ["voices", "library"]
        assert result["default_unchanged"] == "adam_north"

        # Regression (ReferenceError: index is not defined): delegates that
        # declare `required property var modelData` lose Qt 6's implicit
        # `index` injection, so the `highlighted` binding must read a
        # declared `required property int index` instead. Opening a combo
        # must instantiate every delegate and highlight exactly the current
        # row with zero ReferenceErrors.
        result = results["settings_combo_delegates"]
        assert result["reference_errors"] == []
        for name, combo in result["combo_results"].items():
            assert result["opened"][name] is True, name
            assert result["closed"][name] is True, name
            assert combo["delegate_count"] == combo["model_count"], name
            assert combo["highlighted_index"] == combo["current_index"], name
            highlighted = combo["highlighted_delegate"]
            assert highlighted[combo["current_index"]] is True, name
            assert sum(1 for h in highlighted if h) == 1, name

        # Sub-navigation, filter, engine summary (settings_sections, FR-4.2).
        result = results["settings_sections"]
        sections = ["general", "voice", "export", "engine", "models", "updates"]
        assert result["nav_present"] is True
        assert result["nav_button_count"] == 6
        assert result["nav_labels"] == [
            "Chung",
            "Giọng & nhịp đọc",
            "Xuất tệp",
            "Engine & phần cứng",
            "Mô hình",
            "Cập nhật",
        ]
        assert result["nav_current_default"] == "general"
        # Each nav button shows exactly its own section and is the checked one.
        for sid in sections:
            assert result["selection"][sid] == {
                "visible": [sid],
                "checked": [sid],
                "current": sid,
            }, sid
        # One scroller: no flickable nested inside the page scroll, in any
        # section (the Engine one measured with its disclosures open).
        assert result["nested"] == {sid: [] for sid in sections}
        assert result["scrollers"] == ["pageScrollView"]
        # The filter narrows rows by label, diacritic-insensitive, across
        # sections; no nav button claims selection while it filters.
        filt = result["filter"]
        speed = {"sections": ["voice"], "visible": ["speedSpin"], "checked": []}
        assert filt["speed"] == speed
        assert filt["speed_ascii"] == speed
        assert filt["m4b"] == {
            "sections": ["export"],
            "visible": ["m4bBitrateCombo"],
            "checked": [],
        }
        assert result["m4b_bitrate_initial_index"] == 1
        assert result["m4b_bitrate_after_pick"] == "128k"
        assert filt["cuda"]["sections"] == ["engine"]
        assert "cudaRuntimeCard" in filt["cuda"]["visible"]
        assert filt["default_voice"] == {
            "sections": ["voice"],
            "visible": ["settingsDefaultVoiceLink"],
            "checked": [],
        }
        assert filt["updates"]["sections"] == ["updates"]
        assert "settingsUpdatesCard" in filt["updates"]["visible"]
        assert "settingsSupportCard" not in filt["updates"]["visible"]
        assert filt["kofi"] == {
            "sections": ["updates"],
            "visible": ["settingsSupportCard"],
            "checked": [],
        }
        assert filt["support"] == {
            "sections": ["updates"],
            "visible": ["settingsSupportCard"],
            "checked": [],
        }
        assert filt["none"] == {"sections": [], "visible": ["settingsFilterEmpty"], "checked": []}
        assert filt["cleared"] == {"text": "", "sections": ["export"], "empty_visible": False}
        assert filt["jump"] == {"text": "", "sections": ["updates"]}
        assert filt["open_links"] == ["updates", "", "models"]
        # Engine summary card: the status bar's readiness word, the active
        # device · backend · precision, why (the detector note), and the
        # Tự động/CPU/GPU segmented backend.
        summary = result["summary"]
        assert summary["state"] == summary["status_bar_state"]
        assert summary["backend"] == "CPU · ONNX Runtime · int8"
        assert summary["reason"] == "SMOKE NOTE"
        assert summary["reason_visible"] is True
        assert summary["qwen_reason_visible"] is False
        assert summary["segmented_value"] == "auto"
        assert summary["segments"] == ["Tự động", "CPU", "GPU NVIDIA"]
        # Family-specific blocks follow the active profile, both ways.
        assert result["vieneu"] == {
            "settingsBackendCard": True,
            "cudaRuntimeCard": True,
            "qwenDeviceCard": False,
            "precisionDisclosureToggle": True,
            "settingsModelSourceCard": True,
            "settingsQwenModelsCard": False,
            "qwenRuntimeCard": False,
            "qwenModelCard": False,
        }
        assert result["qwen"] == {
            "settingsBackendCard": False,
            "cudaRuntimeCard": False,
            "qwenDeviceCard": True,
            "precisionDisclosureToggle": False,
            "settingsModelSourceCard": False,
            "settingsQwenModelsCard": True,
            "qwenRuntimeCard": True,
            "qwenModelCard": True,
        }
        # Under Qwen the summary names the armed variant and the profile's
        # own status sentence instead of the VieNeu detector note.
        qsum = result["qwen_summary"]
        assert qsum["backend"] == "CPU · GGUF Q8_0 · qwentts.cpp"
        assert qsum["reason_visible"] is True
        assert qsum["reason"] != ""
        assert qsum["note_hidden"] is True
        assert result["vieneu_again"] == result["vieneu"]
        assert result["ai_provider_settings"] == {
            "preserved_present": True,
            "whisper_present": True,
            "advanced_present": True,
            "asr_key_password_echo": True,
            "asr_model_placeholder": "whisper-1",
            "collapsed_before": True,
            "hidden_before": True,
            "visible_after_expand": True,
            "writes": {
                "asrApiBaseUrl": "https://asr.example.com/v1",
                "asrApiModel": "whisper-large-v3-turbo",
                "asrApiKey": "sk-asr-secret",
                "llmModelRefine": "gpt-4.1-mini",
                "llmModelTranslate": "deepseek-chat",
                "llmModelFit": "qwen2.5:14b",
                "llmConcurrency": 4,
                "llmTimeoutS": 180,
                "llmBatchSize": 15,
            },
        }
        # FR-7.1/FR-7.3: AI dubbing runtime + optional-model rows (Task 8.1).
        dub = result["ai_dubbing_rows"]
        assert all(dub["rows_visible"].values()), dub["rows_visible"]
        assert dub["backends"] == [
            ["auto", "whisper_cpp", "openai_api"],
            ["auto", "faster_whisper", "whisper_cpp", "openai_api"],
        ]
        assert dub["backend_note"] == "faster-whisper vắng mặt"
        assert dub["badges"] == {
            "turbo": [True, True],
            "base": [False, False],
            "current": True,
        }
        # Auto mode uploads only behind the opt-in, and only without local ASR.
        assert dub["cloud_toggle_label"] in dub["auto_help"]
        assert "chưa có ASR cục bộ" in dub["auto_help"]
        assert dub["diar_devices"] == ["auto", "cpu", "cuda", "vulkan"]
        assert dub["cloud_fallback"] == [False, True, True]
        assert dub["whisper_guidance"] == [
            False,
            "brew install whisper-cpp",
            False,
            "brew install whisper-cpp",
            False,
            True,
            1,
        ]
        assert dub["ffmpeg_license"] == [True, True]
        ff = dub["ffmpeg"]
        note = "Cài bằng Homebrew: brew install ffmpeg"
        assert "/opt/homebrew/bin/ffmpeg" in ff["system"]["status"]
        assert ff["system"]["install_enabled"] is False
        assert ff["system"]["guidance"] == ""
        assert ff["unpublished"]["install_enabled"] is False
        assert ff["unpublished"]["install_reason"] == note
        assert ff["unpublished"]["guidance"] == note
        assert ff["unpublished"]["status"] != ff["system"]["status"]
        assert ff["published"]["install_enabled"] is True
        assert ff["published"]["guidance"] == ""
        assert ff["busy"] == {"install_enabled": False, "progress_visible": True}
        managed = ff["managed"]
        assert "/data/ffmpeg/bin/ffmpeg" in managed["status"] and "7.1" in managed["status"]
        assert managed["remove_visible"] is True
        assert managed["message"] == "Đã cài đặt ffmpeg 7.1."
        assert ff["system"]["remove_visible"] is False
        assert dub["ffmpeg_calls"] == ["refresh", "install", "remove"]
        assert dub["model_buttons_idle"] == {
            "settingsWhisperVadRow": [True, False],
            "settingsSileroVadRow": [True, True],
            "settingsSpeakerEmbeddingRow": [True, False],
        }
        assert dub["model_calls"] == [
            "download:whisper-vad-silero-v6.2.0",
            "remove:silero-vad",
            "download:speaker-embedding",
        ]
        assert "phân biệt người nói" in dub["speaker_description"]
        # One download at a time: a running op disables every download button.
        assert dub["model_buttons_busy"] == {
            "settingsWhisperVadRow": [False, False],
            "settingsSileroVadRow": [False, True],
            "settingsSpeakerEmbeddingRow": [False, False],
        }
        assert dub["model_busy_status"] == ["Đang tải CAM++…", True]

        # Waveform paint discipline (6.2): hidden waveforms never paint and a
        # replay moves only the playhead (waveform_repaint).
        result = results["waveform_repaint"]
        meters = result["meter_paints_during_stream"]
        assert meters["text"] > 0
        assert result["meter_paints_hidden"] == 0
        assert result["visible_after_envelope"] is True
        assert result["painted_for_envelope"] is True
        # A replay moves the playhead item; no instance repaints its canvas.
        assert result["paints_during_replay"] == {"text": 0, "studio": 0}
        assert result["playhead_visible"] is True
        assert abs(result["playhead_x"] - result["playhead_expected_x"]) <= 1.5
        theme = result["paints_after_theme"]
        assert theme["text"] >= 1
        assert theme["studio"] == 0
        assert result["paints_while_hidden"] == 0
        assert result["hidden_paints_on_show"] >= 1
        assert result["paints_after_envelope"] >= 1
        assert result["paints_after_resize"] >= 1

        profiles = results["settings_engine_profiles"]
        result = profiles["ready"]
        assert result["all_present"] is True
        assert result["combo_count"] == 3  # VieNeu + both Qwen checkpoints
        assert result["combo_index"] == 0  # VieNeu is the default
        assert result["badge_text"] == "Sẵn sàng"
        assert result["device_text"] == "Thiết bị: CPU"
        assert "sẵn sàng" in result["status_text"]
        # Language control: the profile's own list, native names, resolved code.
        # VieNeu is shown here with an EXPLICIT language in effect ("vi"), which
        # is the only state in which its control appears (its engine takes no
        # language argument — see the 6.2 scenario for the unset branch).
        assert result["language_count"] == 2
        assert result["language_labels"] == ["Tiếng Việt", "English"]
        assert result["language_index"] == 0
        assert result["language_visible"] is True
        assert "VieNeu-TTS v3 Turbo" in result["language_note"]

        result = profiles["switch"]
        assert result["calls"] == ["qwen_custom_0_6b"]  # combo → controller
        assert result["combo_index"] == 1
        assert result["language_count"] == 3
        assert result["language_labels"] == ["Auto", "中文", "日本語"]
        assert result["language_index"] == 0  # the profile default is auto
        assert result["language_visible"] is True
        assert "tự nhận diện" in result["auto_note"]
        assert result["language_calls"] == ["zh"]  # picker → controller

        # Readiness branches: the picker never claims a profile is usable when
        # it is not, and shows the profile's own failure reason.
        assert profiles["missing"]["badge_text"] == "Chưa sẵn sàng"
        assert "Cài đặt" in profiles["missing"]["status_text"]
        assert profiles["failed"]["badge_text"] == "Cần chú ý"
        assert profiles["failed"]["status_text"] == "install metadata is corrupt"
        # A runtime that failed to import is the OTHER axis: the reason comes
        # from the host, not from the model error or the generic sentence.
        assert profiles["runtime_failed"]["badge_text"] == "Cần chú ý"
        assert profiles["runtime_failed"]["status_text"] == (
            "the managed Qwen runtime is incomplete: Python module 'sox' is missing."
        )
        assert profiles["unsupported"]["badge_text"] == "Không hỗ trợ"
        assert "không có runtime" in profiles["unsupported"]["status_text"]
        # Switching mid-job is refused by the controller, so the control is
        # disabled rather than offering a call that would only fail.
        assert profiles["busy"]["combo_enabled"] is False


class TestStreamLifecycleSmoke:
    """Two subprocess windows: cancel / error recovery / oversize import on ONE
    real-controller window, and the cross-tab session reset (which also covers
    the full Text-tab generate -> stream -> done -> export cycle).
    """

    @pytest.mark.slow
    def test_stream_cancel_cross_tab_and_error_recovery(self, tmp_path) -> None:
        results = run_driver(tmp_path, ["stream_group", "stream_cross_tab"])

        result = results["stream_cancel"]
        assert result["cancel_visible_mid_stream"] is True
        assert result["saw_session_live"] is True
        assert result["settled_after_cancel"] is True
        assert result["no_audio_retained"] is True
        assert result["waveform_hidden_after_cancel"] is True
        assert result["no_error_banner"] is True
        assert result["toast_visible"] is True
        assert result["toast_text"] == "Đã hủy"
        # Carried from para_stream_cancel: the audio sink hard-stops too.
        assert result["sink_state_after_cancel"] == "StoppedState"

        result = results["para_import_oversize"]
        assert result["invoked"] is True
        assert result["banner_visible"] is True
        assert result["label_visible"] is True
        assert result["mentions_limit"] is True
        assert result["matches_controller_error"] is True
        assert "Split the document" in result["error_text"]
        assert result["editor_empty"] is True

        # Cross-tab session reset (FR-4.2): tab 2 indicator starts fresh. Session
        # 2 also completes the paragraph-tab cycle, so the para_stream_e2e
        # observables (doc_text_sent/segment_count/drain window) live here too.
        result = results["stream_cross_tab"]
        # ── Session 1: Text tab, full cycle ──
        assert result["s1_completed"] is True
        assert result["s1_segments"] >= 1
        assert result["s1_saw_live"] is True
        assert result["s1_wave_visible_during"] is True
        assert result["s1_peak"] > 0.5
        assert result["s1_inactive_after"] is True
        assert result["s1_waveform_hidden_after"] is True
        assert result["s1_history_cleared"] is True
        # Stale-level SETUP evidence: when session 1 ends the indicator still
        # binds session 1's final peak (nothing resets it on done).
        assert result["s1_level_retained_indicator"] == result["s1_level_retained_controller"]
        assert result["s1_level_retained_indicator"] > 0.5

        # ── Session 2: Paragraph/File tab, SAME controller/shell ──
        assert result["p_generate_enabled"] is True
        assert result["s2_session_started"] is True
        assert result["s2_level_at_activation"] == 0.0
        assert result["s2_indicator_level_at_activation"] == 0.0
        # The leak guard: at session start (before any chunk can have arrived,
        # the fake delays chunks) BOTH the controller property and THIS tab's
        # indicator read 0 — not tab 1's retained peak.
        assert result["s2_level_reset_controller"] is True
        assert result["s2_indicator_fresh_level"] is True
        # NOTE: tab 2's hidden-subtree historyCount is NOT readable reliably
        # mid-session (StackLayout-deferred binding side effects — same family
        # as the visible-binding gotcha); its post-session clear is asserted
        # below once this tab is current and settled.
        assert result["s2_completed"] is True
        assert result["s2_has_audio"] is True
        # The paragraph submit sent THIS tab's document through the stream seam
        # in one call (moved from para_stream_e2e).
        assert "Đoạn thứ nhất." in result["s2_doc_text_sent"]
        assert "Đoạn thứ hai." in result["s2_doc_text_sent"]
        assert result["s2_segment_count"] >= 1
        assert result["s2_saw_live"] is True
        assert result["s2_wave_visible_during"] is True
        assert result["s2_peak"] > 0.5
        # Drain window (rqy): the meter outlives done until the sink's buffered
        # tail played out, then hides.
        assert result["s2_done_stream_draining"] is True
        assert result["s2_drained_stream_inactive"] is True
        assert result["s2_done_inactive"] is True
        assert result["s2_done_waveform_hidden"] is True
        assert result["s2_history_cleared_on_end"] is True
        assert result["s2_progress_final"] == 1.0
        # Export affordance restored after BOTH sessions.
        assert result["export_ok_after_both"] is True
        assert result["last_export_path"].endswith(".wav")

        # Mid-stream error recovery: generic error, then successful regenerate.
        result = results["stream_error_recover"]
        # ── Phase 1: mid-stream failure ──
        assert result["settled_after_error"] is True
        assert result["error_visible"] is True
        assert "boom-session-1" in result["error_text"]
        # A generic error must NOT raise the models-missing overlay.
        assert result["models_missing_absent"] is True
        assert result["no_audio_from_failed_session"] is True
        # Error (not cancel): silent-reset toast stays absent, sink hard-stops.
        assert result["toast_absent"] is True
        assert result["sink_state_after_error"] == "StoppedState"
        assert result["waveform_hidden_after_error"] is True

        # ── Phase 2: successful recovery on the same controller/shell ──
        assert result["regenerate_enabled"] is True
        assert result["recovered_stream_started"] is True
        # Fresh session: level reset to 0, error cleared at submit time.
        assert result["recovered_level_reset"] is True
        assert result["error_cleared_at_start"] is True
        assert result["recovery_completed"] is True
        assert result["recovered_busy_false"] is True
        assert result["recovered_stream_inactive"] is True
        assert result["recovered_waveform_hidden"] is True
        assert result["recovered_error_still_clear"] is True
        assert result["export_ok_after_recovery"] is True
        assert result["last_export_path"].endswith(".wav")


# ── Audiobook tab (FR-A7) ────────────────────────────────────────────────────
# Same subprocess/driver discipline as above: a fake audiobook controller
# (mirroring AudiobookController's QML surface) + minimal fake app controller
# are injected through create_app factories; NO model, NO QtMultimedia.

AUDIOBOOK_DRIVER = textwrap.dedent(
    """
    import faulthandler
    import gc
    import json
    import sys
    import time

    from PySide6.QtCore import (
        Q_ARG,
        Property,
        QObject,
        QThread,
        QTimer,
        Signal,
        Slot,
    )
    from PySide6.QtQml import QQmlApplicationEngine

    from vienetts_app.app import create_app, wait_for_tabs
    from vienetts_app.ui.audiobook_controller import CHAPTER_ROLES
    from vienetts_app.ui.list_models import DictListModel

    tmp = sys.argv[1]
    scenarios = sys.argv[2].split(",")

    GROUPS = [
        {
            "label": "Bắc",
            "voices": [{"id": "Minh Đức", "label": "Minh Đức — Nam · Bắc · tin tức"}],
        }
    ]


    class FakeAppController(QObject):
        voicesChanged = Signal()
        busyChanged = Signal()
        errorTextChanged = Signal()
        # create_app connects this for the live language swap.
        languageChanged = Signal()
        modelsMissingChanged = Signal()

        # REAL property (not a plain attr): Main.qml's models-missing scrim
        # binds controller.modelsMissing, and an undefined read leaves the
        # overlay at its default visible=true — eating every real mouse
        # event below it. False keeps the scrim out of the way.
        _models_missing = False

        @Property(bool, notify=modelsMissingChanged)
        def modelsMissing(self):
            return self._models_missing

        # Plain attrs for the Main.qml/other-tab bindings this scenario never
        # drives (undefined reads would spam warnings, not crash).
        audioAvailable = True
        streamActive = False
        streamLevel = 0.0
        hasAudio = False
        lastExportPath = ""
        progress = 0.0
        consentGiven = False
        # create_app reads this off any controller (translator install).
        appliedLanguage = "vi"
        speed = 1.0
        silenceP = 0.15

        def __init__(self):
            super().__init__()
            self._voices = GROUPS
            self._busy = False
            self._error = ""
            self.defaultVoice = "Minh Đức"
            self.file_playback = None

        def attach_file_playback(self, playback):
            # create_app wires the temp-file replay player onto any
            # controller (RAM replay, other session's feature); the fake
            # just records the seam.
            self.file_playback = playback

        @Property("QVariantList", notify=voicesChanged)
        def voices(self):
            return self._voices

        @Property(bool, notify=busyChanged)
        def busy(self):
            return self._busy

        @busy.setter
        def busy(self, value):
            self._busy = bool(value)
            self.busyChanged.emit()

        @Property(str, notify=errorTextChanged)
        def errorText(self):
            return self._error


    class FakeAudiobook(QObject):
        booksChanged = Signal()
        currentBookIdChanged = Signal()
        currentBookTitleChanged = Signal()
        currentBookAuthorChanged = Signal()
        chaptersChanged = Signal()
        chapterSummaryChanged = Signal()
        currentChapterChanged = Signal()
        playerStateChanged = Signal()
        positionMsChanged = Signal()
        durationMsChanged = Signal()
        chapterEnvelopeChanged = Signal()
        renderProgressChanged = Signal()
        renderingIndexChanged = Signal()
        autoAdvanceChanged = Signal()
        renderVoiceChanged = Signal()
        errorTextChanged = Signal()
        readerOpenChanged = Signal()
        paragraphsChanged = Signal()
        activeParagraphChanged = Signal()
        activeSpanChanged = Signal()
        syncAvailableChanged = Signal()
        renderEtaMsChanged = Signal()
        renderAllTotalChanged = Signal()
        renderAllDoneChanged = Signal()
        loadingChanged = Signal()
        exportingChanged = Signal()
        exportProgress = Signal(int, int)
        exportFinished = Signal(int, str)

        def __init__(self):
            super().__init__()
            self._books = []
            self._loading_book_id = ""
            self._exporting = False
            self._current_book_id = ""
            self._current_book_title = ""
            self._current_book_author = ""
            self._chapters = []
            self._current_chapter = -1
            self._player_state = "stopped"
            self._position_ms = 0
            self._duration_ms = 0
            self._chapter_envelope = []
            self._render_progress = 0.0
            self._rendering_index = -1
            self._auto_advance = True
            self._render_voice = ""
            self._error_text = ""
            self._reader_open = False
            self._paragraphs = []
            self._active_paragraph = -1
            self._active_char_start = -1
            self._active_char_end = -1
            self._sync_available = False
            self._render_eta_ms = -1
            self._render_all_total = 0
            self._render_all_done = 0
            self.hits = []
            # Same row-level surface as AudiobookController: drivers keep
            # assigning `_chapters` + emitting chaptersChanged, and the model
            # and scalar summaries follow that signal.
            self._chapter_model = DictListModel(CHAPTER_ROLES, key="index", parent=self)
            self.chaptersChanged.connect(self._sync_chapter_model)
            self.chaptersChanged.connect(self.chapterSummaryChanged)
            self.currentChapterChanged.connect(self.chapterSummaryChanged)

        def _sync_chapter_model(self):
            self._chapter_model.sync(self._chapters)

        @Property(QObject, constant=True)
        def chapterModel(self):
            return self._chapter_model

        @Property(int, notify=chapterSummaryChanged)
        def chapterCount(self):
            return len(self._chapters)

        @Property(int, notify=chapterSummaryChanged)
        def readyChapterCount(self):
            return sum(1 for c in self._chapters if c.get("ready"))

        @Property(str, notify=chapterSummaryChanged)
        def currentChapterTitle(self):
            if self._current_chapter < 0 or not self._chapters:
                return ""
            return self._chapters[min(self._current_chapter, len(self._chapters) - 1)]["title"]

        @Property(bool, notify=chapterSummaryChanged)
        def currentChapterReady(self):
            return 0 <= self._current_chapter < len(self._chapters) and bool(
                self._chapters[self._current_chapter].get("ready")
            )

        @Property("QVariantList", notify=booksChanged)
        def books(self):
            return self._books

        @Property(bool, notify=loadingChanged)
        def loading(self):
            return bool(self._loading_book_id)

        @Property(bool, notify=exportingChanged)
        def exporting(self):
            return self._exporting

        @Property(str, notify=loadingChanged)
        def loadingBookId(self):
            return self._loading_book_id

        @Property(str, notify=currentBookIdChanged)
        def currentBookId(self):
            return self._current_book_id

        @Property(str, notify=currentBookTitleChanged)
        def currentBookTitle(self):
            return self._current_book_title

        @Property(str, notify=currentBookAuthorChanged)
        def currentBookAuthor(self):
            return self._current_book_author

        @Property("QVariantList", notify=chaptersChanged)
        def chapters(self):
            return self._chapters

        @Property(int, notify=currentChapterChanged)
        def currentChapterIndex(self):
            return self._current_chapter

        @Property(str, notify=playerStateChanged)
        def playerState(self):
            return self._player_state

        @Property(int, notify=positionMsChanged)
        def positionMs(self):
            return self._position_ms

        @Property(int, notify=durationMsChanged)
        def durationMs(self):
            return self._duration_ms

        @Property("QVariantList", notify=chapterEnvelopeChanged)
        def chapterEnvelope(self):
            return self._chapter_envelope

        @chapterEnvelope.setter
        def chapterEnvelope(self, value):
            buckets = list(value)
            if buckets != self._chapter_envelope:
                self._chapter_envelope = buckets
                self.chapterEnvelopeChanged.emit()

        @Property(float, notify=renderProgressChanged)
        def renderProgress(self):
            return self._render_progress

        @Property(int, notify=renderingIndexChanged)
        def renderingIndex(self):
            return self._rendering_index

        @Property(str, notify=renderVoiceChanged)
        def renderVoice(self):
            return self._render_voice

        @Property(str, notify=errorTextChanged)
        def errorText(self):
            return self._error_text

        @Property(bool, notify=autoAdvanceChanged)
        def autoAdvance(self):
            return self._auto_advance

        @autoAdvance.setter
        def autoAdvance(self, value):
            self._auto_advance = bool(value)
            self.autoAdvanceChanged.emit()

        @Property(bool, notify=readerOpenChanged)
        def readerOpen(self):
            return self._reader_open

        @readerOpen.setter
        def readerOpen(self, value):
            self._reader_open = bool(value)
            self.readerOpenChanged.emit()

        @Property("QVariantList", notify=paragraphsChanged)
        def paragraphs(self):
            return self._paragraphs

        @Property(int, notify=activeParagraphChanged)
        def activeParagraph(self):
            return self._active_paragraph

        @Property(int, notify=activeSpanChanged)
        def activeCharStart(self):
            return self._active_char_start

        @Property(int, notify=activeSpanChanged)
        def activeCharEnd(self):
            return self._active_char_end

        @Property(bool, notify=syncAvailableChanged)
        def syncAvailable(self):
            return self._sync_available

        @Property(int, notify=renderEtaMsChanged)
        def renderEtaMs(self):
            return self._render_eta_ms

        @Property(int, notify=renderAllTotalChanged)
        def renderAllTotal(self):
            return self._render_all_total

        @Property(int, notify=renderAllDoneChanged)
        def renderAllDone(self):
            return self._render_all_done

        @Slot(str, result=bool)
        def openEpub(self, path):
            self.hits.append(["openEpub", str(path)])
            return True

        @Slot(str, result=bool)
        def openBook(self, book_id):
            self.hits.append(["openBook", str(book_id)])
            return True

        @Slot(str)
        def removeBook(self, book_id):
            self.hits.append(["removeBook", str(book_id)])

        @Slot(int)
        def playChapter(self, index):
            self.hits.append(["playChapter", int(index)])

        @Slot()
        def pause(self):
            self.hits.append(["pause"])

        @Slot()
        def resume(self):
            self.hits.append(["resume"])

        @Slot(int)
        def seek(self, ms):
            self.hits.append(["seek", int(ms)])

        @Slot()
        def prevChapter(self):
            self.hits.append(["prevChapter"])

        @Slot()
        def nextChapter(self):
            self.hits.append(["nextChapter"])

        @Slot(int)
        def renderChapter(self, index):
            self.hits.append(["renderChapter", int(index)])

        @Slot()
        def renderAllPending(self):
            self.hits.append(["renderAllPending"])

        @Slot()
        def cancelRender(self):
            self.hits.append(["cancelRender"])

        @Slot(str, result=bool)
        def exportAllReady(self, dest_dir):
            self.hits.append(["exportAllReady", str(dest_dir)])
            return True

        @Slot(str, str, result=bool)
        def exportAudiobook(self, dest_dir, format_mode):
            self.hits.append(["exportAudiobook", str(dest_dir), str(format_mode)])
            return True

        @Slot()
        def cancelExport(self):
            self.hits.append(["cancelExport"])

        @Slot(int)
        def seekToParagraph(self, index):
            self.hits.append(["seekToParagraph", int(index)])

        @Slot(result=bool)
        def copyChapter(self):
            self.hits.append(["copyChapter"])
            return True


    # Hang diagnostics: dump every thread's stack to stderr shortly before
    # the parent's 120 s subprocess timeout kills this process.
    faulthandler.dump_traceback_later(105, exit=False)

    results = {}
    for scenario in scenarios:
        print(f"[driver] scenario {scenario}", file=sys.stderr, flush=True)
        out = {"scenario": scenario}
        fake_ab = FakeAudiobook()
        fake_app = FakeAppController()

        app, engine = create_app(
            controller_factory=lambda: fake_app,
            playback_factory=lambda: QObject(),
            audiobook_factory=lambda controller: fake_ab,
        )
        window = engine.rootObjects()[0]
        assert wait_for_tabs(app, window), "tab Loaders never became ready"
        # Tabs are prebuilt after the first frame; bindings only settle once
        # the tab is CURRENT (same rule as the paragraph/cloning scenarios).
        bridge = engine.rootContext().contextProperty("bridge")
        bridge.setCurrentTab("audiobook")
        app.processEvents()
        ab_tab = [o for o in window.findChildren(QObject) if o.objectName() == "audiobookTab"][0]

        def afind(name):
            return [o for o in ab_tab.findChildren(QObject) if o.objectName() == name]

        def item_walk(root):
            out_items, stack = [], [root]
            while stack:
                it = stack.pop()
                out_items.append(it)
                stack.extend(it.childItems())
            return out_items

        def ifind(name):
            content = ab_tab.property("contentItem")
            return [i for i in item_walk(content) if i.objectName() == name]

        def wait_ms(ms):
            for _ in range(ms // 50):
                QThread.msleep(50)
                app.processEvents()

        if scenario == "ab_group_a":
            names = {o.objectName() for o in ab_tab.findChildren(QObject)}
            names.add(ab_tab.objectName())
            expected = [
                "audiobookTab", "addEpubButton", "epubDialog", "shelfEmptyLabel",
                "audiobookBookCard", "chapterList", "renderAllButton",
                "exportAllButton", "audiobookExportMenu",
                "exportEpub3MenuItem", "exportM4bMenuItem",
                "exportMp3MenuItem", "exportWavMenuItem",
                "cancelExportButton", "autoAdvanceToggle", "voicePicker",
                "prevChapterButton", "playPauseButton", "nextChapterButton",
                "readerToggleButton", "readerCard", "readerView",
                "renderEtaLabel", "renderAllProgressBar", "renderAllProgressLabel",
                "positionLabel", "durationLabel", "seekSlider",
                "chapterWaveform",
                "audiobookErrorBanner", "audiobookErrorLabel", "playerDock",
                "readerCloseButton", "audiobookLanguagePicker", "studioButton",
                "readerCopyButton", "exportAllDialog", "bookShelfList",
                # FR-4.1 master–detail
                "audiobookLibrary", "shelfDropHint", "audiobookBookMeta",
                "audiobookBody", "readerSlot",
            ]
            out["objectnames"] = sorted(expected)
            out["missing"] = [n for n in expected if n not in names]
            out["shelf_empty_visible"] = bool(afind("shelfEmptyLabel")[0].property("visible"))
            out["book_card_hidden"] = not bool(afind("audiobookBookCard")[0].property("visible"))
            docks = afind("playerDock")
            out["dock_found"] = len(docks)
            out["dock_hidden_no_book"] = len(docks) == 1 and not bool(docks[0].property("visible"))
            nav_labels = [
                str(i.property("text"))
                for i in item_walk(window.property("contentItem"))
                if i.objectName() == "" and str(i.property("text") or "") == "Sách nói"
            ]
            out["nav_label_present"] = len(nav_labels) >= 1

            # ── loaded state: a book + chapters land → card, shelf, badges,
            # transport/batch icons (merged from ab_book) ──
            fake_ab._books = [{
                "id": "abc123", "title": "Sách thử nghiệm",
                "author": "Tác Giả A", "chapterCount": 3,
            }]
            fake_ab._current_book_id = "abc123"
            fake_ab._current_book_title = "Sách thử nghiệm"
            fake_ab._current_book_author = "Tác Giả A"
            fake_ab._chapters = [
                {"index": 0, "title": "Chương một", "chars": 61, "status": "ready",
                 "error": "", "current": True, "ready": True},
                {"index": 1, "title": "Chương hai", "chars": 95, "status": "pending",
                 "error": "", "current": False, "ready": False},
                {"index": 2, "title": "Chương 3", "chars": 84, "status": "failed",
                 "error": "engine exploded", "current": False, "ready": False},
            ]
            fake_ab._current_chapter = 0
            fake_ab.booksChanged.emit()
            fake_ab.currentBookIdChanged.emit()
            fake_ab.currentBookTitleChanged.emit()
            fake_ab.currentBookAuthorChanged.emit()
            fake_ab.chaptersChanged.emit()
            fake_ab.currentChapterChanged.emit()
            app.processEvents()
            out["book_card_visible"] = bool(afind("audiobookBookCard")[0].property("visible"))
            out["chapter_rows"] = len(ifind("chapterRow"))
            out["shelf_rows"] = len(ifind("shelfRow"))
            subtitle = ifind("shelfRowSubtitle")[0]
            out["shelf_subtitle_idle"] = subtitle.property("text")
            fake_ab._loading_book_id = "abc123"
            fake_ab.loadingChanged.emit()
            app.processEvents()
            out["shelf_subtitle_loading"] = subtitle.property("text")
            fake_ab._loading_book_id = ""
            fake_ab.loadingChanged.emit()
            app.processEvents()
            export_button = afind("exportAllButton")[0]
            cancel_export_btn = afind("cancelExportButton")[0]
            out["export_idle"] = [export_button.property("text"), export_button.property("enabled")]
            out["cancel_export_idle_visible"] = bool(cancel_export_btn.property("visible"))
            fake_ab._exporting = True
            fake_ab.exportingChanged.emit()
            fake_ab.exportProgress.emit(0, 3)
            fake_ab.exportProgress.emit(2, 3)
            app.processEvents()
            out["export_busy"] = [export_button.property("text"), export_button.property("enabled")]
            out["cancel_export_busy_visible"] = bool(cancel_export_btn.property("visible"))
            before_cancel_hits = len(fake_ab.hits)
            from pathlib import Path
            from PySide6.QtCore import QMetaObject

            QMetaObject.invokeMethod(cancel_export_btn, "click")
            app.processEvents()
            out["cancel_export_hit"] = fake_ab.hits[before_cancel_hits:] == [["cancelExport"]]
            fake_ab._exporting = False
            fake_ab.exportingChanged.emit()
            app.processEvents()

            # Cover tile: initials fallback when coverUrl is absent, Image when valid PNG exists.
            out["cover_image_hidden_without_url"] = not bool(
                ifind("shelfCoverImage")[0].property("visible")
            )
            out["cover_initials_visible_without_url"] = bool(
                ifind("shelfCoverInitials")[0].property("visible")
            )
            from PySide6.QtGui import QColor, QImage
            from vienetts_app.core.paths import path_to_file_url

            cover_png = Path(sys.argv[1]) / "shelf_cover.png"
            img = QImage(16, 20, QImage.Format.Format_RGBA8888)
            img.fill(QColor("#336699"))
            img.save(str(cover_png))
            fake_ab._books = [{
                "id": "abc123", "title": "Sách thử nghiệm",
                "author": "Tác Giả A", "chapterCount": 3,
                "coverUrl": path_to_file_url(cover_png),
            }]
            fake_ab.booksChanged.emit()
            for _ in range(20):
                app.processEvents()
                if ifind("shelfCoverImage") and ifind("shelfCoverImage")[0].property("visible"):
                    break
                QThread.msleep(25)
            out["cover_image_visible_with_url"] = bool(
                ifind("shelfCoverImage")[0].property("visible")
            )
            out["cover_initials_hidden_with_url"] = not bool(
                ifind("shelfCoverInitials")[0].property("visible")
            )
            out["shelf_empty_hidden"] = not bool(afind("shelfEmptyLabel")[0].property("visible"))
            badges = ifind("chapterStatusBadge")
            out["status_badges"] = len(badges)
            out["error_chips"] = len([c for c in ifind("chapterErrorLabel")
                                      if c.property("visible")])
            out["render_buttons"] = len([b for b in ifind("chapterRenderButton")
                                         if b.property("visible")])
            out["prev_enabled"] = bool(afind("prevChapterButton")[0].property("enabled"))

            # ── FR-4.1 master–detail (same loaded book) ──
            from PySide6.QtCore import QPointF
            from PySide6.QtGui import QAccessible
            from PySide6.QtQuick import QQuickItem

            md = {}

            def settle(width, height):
                window.setWidth(width)
                window.setHeight(height)
                for _ in range(6):
                    window.grabWindow()
                    app.processEvents()
                    wait_ms(50)

            def qitem(name):
                return next(
                    (o for o in ab_tab.findChildren(QQuickItem) if o.objectName() == name),
                    None,
                ) or next((i for i in ifind(name)), None)

            def box(item):
                tl = item.mapToScene(QPointF(0, 0))
                return [tl.x(), tl.y(), tl.x() + item.width(), tl.y() + item.height()]

            def acc_name(item):
                iface = QAccessible.queryAccessibleInterface(item)
                return "" if iface is None else iface.text(QAccessible.Text.Name)

            def nested_flickables():
                nested = []
                for it in item_walk(ab_tab.property("contentItem")):
                    if not it.inherits("QQuickFlickable") or not it.isVisible():
                        continue
                    md.setdefault("scrollers", set()).add(it.objectName())
                    cur = it.parentItem()
                    while cur is not None and cur is not ab_tab:
                        if cur.inherits("QQuickFlickable"):
                            nested.append([it.objectName(), cur.objectName()])
                            break
                        cur = cur.parentItem()
                return nested

            settle(1120, 740)
            md["nested_1120"] = nested_flickables()
            names_now = {o.objectName() for o in ab_tab.findChildren(QObject)}
            md["page_scroll_present"] = "pageScrollView" in names_now
            card = qitem("audiobookBookCard")
            clist = qitem("chapterList")
            dock_item = qitem("playerDock")
            library = qitem("audiobookLibrary")
            md["card_box"] = box(card)
            md["list_box"] = box(clist)
            md["dock_box"] = box(dock_item)
            md["library_box"] = box(library)
            md["library_visible"] = library.isVisible()
            md["dock_wide_1120"] = bool(dock_item.property("wide"))
            # Every dock control ends inside the dock (no clipped option row).
            dock_right = box(dock_item)[2]
            md["dock_overflow_1120"] = [
                n for n in ("autoAdvanceToggle", "readerToggleButton", "durationLabel",
                            "nextChapterButton")
                if qitem(n).isVisible() and box(qitem(n))[2] > dock_right + 0.5
            ]
            md["reader_docked_1120"] = bool(ab_tab.property("readerDocked"))
            md["reader_visible_1120"] = qitem("readerCard").isVisible()
            md["toggle_visible_1120"] = qitem("readerToggleButton").isVisible()
            # Restored copy: the detail meta line and the shelf drop hint.
            md["book_meta"] = str(qitem("audiobookBookMeta").property("text"))
            md["drop_hint"] = str(qitem("shelfDropHint").property("text"))
            md["drop_hint_visible"] = qitem("shelfDropHint").isVisible()
            # Chapter row actions: every visible button names itself.
            row_buttons = []
            for row in ifind("chapterRow"):
                for it in item_walk(row):
                    if it.inherits("QQuickAbstractButton") and it.isVisible():
                        row_buttons.append([it.objectName(), acc_name(it)])
            md["row_buttons"] = sorted(row_buttons)
            # Status chips keep the 12 px floor.
            md["chip_px"] = sorted(
                {
                    int(t.property("font").pixelSize())
                    for b in ifind("chapterStatusBadge")
                    for t in item_walk(b)
                    if t.inherits("QQuickText")
                }
            )

            # ≥1200 px: the reader sits beside the chapter list, no toggle.
            settle(1280, 800)
            md["nested_1280"] = nested_flickables()
            md["reader_docked_1280"] = bool(ab_tab.property("readerDocked"))
            reader_item = qitem("readerCard")
            md["reader_visible_1280"] = reader_item.isVisible()
            md["reader_open_flag_1280"] = fake_ab._reader_open
            md["toggle_visible_1280"] = qitem("readerToggleButton").isVisible()
            md["close_visible_1280"] = qitem("readerCloseButton").isVisible()
            md["reader_box_1280"] = box(reader_item)
            md["list_box_1280"] = box(qitem("chapterList"))
            md["dock_box_1280"] = box(qitem("playerDock"))
            settle(1120, 740)
            md["reader_visible_back_1120"] = qitem("readerCard").isVisible()
            md["scrollers"] = sorted(md.get("scrollers", ()))
            results["ab_master_detail"] = md

            results["ab_render_states"] = out
            out = {"scenario": "ab_export_url"}
            fake_ab.hits = []
            fake_ab._player_state = "stopped"
            fake_ab.playerStateChanged.emit()
            fake_ab.chapterEnvelope = []
            fake_ab._rendering_index = -1
            fake_ab._render_progress = 0.0
            fake_ab._render_eta_ms = -1
            fake_ab._render_all_total = 0
            fake_ab._render_all_done = 0
            for _sig in (fake_ab.renderingIndexChanged, fake_ab.renderProgressChanged,
                         fake_ab.renderEtaMsChanged, fake_ab.renderAllTotalChanged,
                         fake_ab.renderAllDoneChanged):
                _sig.emit()
            app.processEvents()
            from PySide6.QtCore import QMetaObject, QUrl

            # exportAllDialog.onAccepted routes through the root exportAllTo
            # seam: the folder URL must arrive decoded, with no stray slash
            # before a Windows drive letter (the toString().substring(7) bug
            # this dialog kept after the repo-wide toLocalPath fix).
            QMetaObject.invokeMethod(
                ab_tab, "exportAllTo",
                Q_ARG("QVariant", QUrl("file:///C:/Users/trung/Nh%E1%BA%A1c")),
            )
            QMetaObject.invokeMethod(
                ab_tab, "exportAllTo",
                Q_ARG("QVariant", QUrl("file:///home/u/VieNeuTTS%20Test")),
            )
            app.processEvents()
            out["hits"] = [list(h) for h in fake_ab.hits]

            results["ab_export_url"] = out
            out = {"scenario": "ab_dock_reader"}
            fake_ab.hits = []
            fake_ab._player_state = "stopped"
            fake_ab.playerStateChanged.emit()
            fake_ab.chapterEnvelope = []
            fake_ab._rendering_index = -1
            fake_ab._render_progress = 0.0
            fake_ab._render_eta_ms = -1
            fake_ab._render_all_total = 0
            fake_ab._render_all_done = 0
            for _sig in (fake_ab.renderingIndexChanged, fake_ab.renderProgressChanged,
                         fake_ab.renderEtaMsChanged, fake_ab.renderAllTotalChanged,
                         fake_ab.renderAllDoneChanged):
                _sig.emit()
            app.processEvents()
            from PySide6.QtCore import QMetaObject

            # ── dock geometry (merged from ab_dock): the no-book state first,
            # then the loaded state, then the reader overlay's placement. The
            # dock/overlay are siblings of the page shell, so their placement
            # relative to the TAB is the contract, not placement in the column. ──
            def rect_in_tab(item):
                pos = item.mapToItem(ab_tab, 0, 0)
                return (
                    pos.x(),
                    pos.y(),
                    float(item.property("width")),
                    float(item.property("height")),
                )

            # (The no-book hidden-dock state is asserted by ab_render_states.)
            docks = afind("playerDock")
            out["dock"] = {"dock_found": len(docks)}

            fake_ab._books = [{
                "id": "abc123", "title": "Sách thử nghiệm",
                "author": "Tác Giả A", "chapterCount": 2,
            }]
            fake_ab._current_book_id = "abc123"
            fake_ab._current_book_title = "Sách thử nghiệm"
            fake_ab._current_book_author = "Tác Giả A"
            fake_ab._chapters = [
                {"index": 0, "title": "Chương một", "chars": 61, "status": "ready",
                 "error": "", "current": True, "ready": True},
                {"index": 1, "title": "Chương hai", "chars": 95, "status": "pending",
                 "error": "", "current": False, "ready": False},
            ]
            fake_ab._current_chapter = 0
            for sig in (fake_ab.booksChanged, fake_ab.currentBookIdChanged,
                        fake_ab.currentBookTitleChanged, fake_ab.currentBookAuthorChanged,
                        fake_ab.chaptersChanged, fake_ab.currentChapterChanged):
                sig.emit()
            app.processEvents()
            wait_ms(150)

            dock = docks[0]
            tab_w = float(ab_tab.property("width"))
            tab_h = float(ab_tab.property("height"))
            pad = float(ab_tab.property("padding"))
            dx, dy, dw, dh = rect_in_tab(dock)
            out["dock"]["dock_visible_with_book"] = bool(dock.property("visible"))
            # Pinned to the tab bottom, respecting the pane padding, and hosting
            # the whole transport (single instance of each control).
            out["dock"]["dock_flush_bottom"] = abs((dy + dh) - (tab_h - pad)) <= 2
            out["dock"]["dock_padded_width"] = abs(dw - (tab_w - 2 * pad)) <= 2
            out["dock"]["transport_in_dock"] = (
                len(dock.findChildren(QObject, "seekSlider")) == 1
                and len(dock.findChildren(QObject, "playPauseButton")) == 1
                and len(dock.findChildren(QObject, "readerToggleButton")) == 1
            )
            out["dock"]["reader_not_in_dock"] = (
                len(dock.findChildren(QObject, "readerCard")) == 0
            )

            # Reader overlay: hidden until asked, then fills the tab area ABOVE
            # the dock (full padded width) while the dock stays visible.
            out["dock"]["reader_hidden_before"] = not bool(
                afind("readerCard")[0].property("visible")
            )
            QMetaObject.invokeMethod(afind("readerToggleButton")[0], "click")
            app.processEvents()
            out["dock"]["reader_open_after_toggle"] = fake_ab._reader_open
            card = afind("readerCard")[0]
            out["dock"]["reader_visible_after"] = bool(card.property("visible"))
            cx, cy, cw, ch = rect_in_tab(card)
            out["dock"]["reader_padded_width"] = abs(cw - (tab_w - 2 * pad)) <= 2
            out["dock"]["reader_sits_above_dock"] = 0 <= (dy - (cy + ch)) <= 20
            out["dock"]["dock_still_visible"] = bool(dock.property("visible"))

            # The overlay's own close affordance retreats the reader.
            close_btns = afind("readerCloseButton")
            out["dock"]["close_found"] = len(close_btns)
            if close_btns:
                QMetaObject.invokeMethod(close_btns[0], "click")
                app.processEvents()
            out["dock"]["reader_closed_after_close"] = not bool(card.property("visible"))
            out["dock"]["reader_state_closed"] = fake_ab._reader_open is False
            # Snapshot: the reader checks below keep appending to fake_ab.hits.
            out["dock"]["hits"] = list(fake_ab.hits)

            # ── dock skin (FR-2.4): 44 px prev/next icon buttons with
            # accessible names around a LARGER (non-primary) play, and the
            # auto-advance toggle inside the player, bound to the flag. ──
            from PySide6.QtGui import QAccessible
            from PySide6.QtQuick import QQuickItem

            def ab_item(name):
                return next(
                    o for o in ab_tab.findChildren(QQuickItem)
                    if o.objectName() == name
                )

            def acc_name(item):
                iface = QAccessible.queryAccessibleInterface(item)
                return None if iface is None else iface.text(QAccessible.Text.Name)

            window.grabWindow()
            app.processEvents()
            skin = {}
            prev_b = ab_item("prevChapterButton")
            next_b = ab_item("nextChapterButton")
            play_b = ab_item("playPauseButton")
            skin["prev_size"] = [round(prev_b.width()), round(prev_b.height())]
            skin["next_size"] = [round(next_b.width()), round(next_b.height())]
            skin["play_size"] = [round(play_b.width()), round(play_b.height())]
            skin["prev_name"] = acc_name(prev_b)
            skin["next_name"] = acc_name(next_b)
            skin["play_variant"] = play_b.property("variant")
            skin["nav_in_dock"] = all(
                len(dock.findChildren(QObject, n)) == 1
                for n in ("prevChapterButton", "nextChapterButton", "chapterWaveform")
            )
            # Toggle lives in the player, not in the book card header.
            skin["toggle_in_dock"] = len(dock.findChildren(QObject, "autoAdvanceToggle")) == 1
            skin["toggle_in_book_card"] = len(
                afind("audiobookBookCard")[0].findChildren(QObject, "autoAdvanceToggle")
            )
            # Clicks route to the controller: current chapter 0 → only "next"
            # is enabled; move to chapter 1 and "prev" works.
            nav_before = len(fake_ab.hits)
            skin["prev_enabled_at_0"] = bool(prev_b.property("enabled"))
            QMetaObject.invokeMethod(next_b, "click")
            app.processEvents()
            fake_ab._current_chapter = 1
            fake_ab.currentChapterChanged.emit()
            app.processEvents()
            skin["next_enabled_at_last"] = bool(next_b.property("enabled"))
            QMetaObject.invokeMethod(prev_b, "click")
            app.processEvents()
            skin["nav_hits"] = list(fake_ab.hits[nav_before:])
            del fake_ab.hits[nav_before:]
            fake_ab._current_chapter = 0
            fake_ab.currentChapterChanged.emit()
            app.processEvents()
            # Strict binding both ways: click writes the flag; a controller
            # change re-checks the toggle.
            toggle = afind("autoAdvanceToggle")[0]
            fake_ab.autoAdvance = True
            app.processEvents()
            QMetaObject.invokeMethod(toggle, "click")
            app.processEvents()
            skin["flag_after_click"] = fake_ab.autoAdvance
            fake_ab.autoAdvance = True
            app.processEvents()
            skin["checked_after_controller"] = bool(toggle.property("checked"))
            out["dock"]["skin"] = skin

            # ── reader overlay contents (ab_reader's own body) ──
            fake_ab._books = [{
                "id": "abc123", "title": "Sách thử nghiệm",
                "author": "Tác Giả A", "chapterCount": 2,
            }]
            fake_ab._current_book_id = "abc123"
            fake_ab._current_book_title = "Sách thử nghiệm"
            fake_ab._current_book_author = "Tác Giả A"
            fake_ab._chapters = [
                {"index": 0, "title": "Chương một", "chars": 61, "status": "ready",
                 "error": "", "current": True, "ready": True},
                {"index": 1, "title": "Chương hai", "chars": 95, "status": "pending",
                 "error": "", "current": False, "ready": False},
            ]
            fake_ab._current_chapter = 0
            for sig in (fake_ab.booksChanged, fake_ab.currentBookIdChanged,
                        fake_ab.currentBookTitleChanged, fake_ab.currentBookAuthorChanged,
                        fake_ab.chaptersChanged, fake_ab.currentChapterChanged):
                sig.emit()
            app.processEvents()
            # Hidden until the user asks for it.
            out["reader_hidden_before"] = not bool(afind("readerCard")[0].property("visible"))
            QMetaObject.invokeMethod(afind("readerToggleButton")[0], "click")
            app.processEvents()
            out["reader_open_after_toggle"] = fake_ab._reader_open
            out["reader_visible_after"] = bool(afind("readerCard")[0].property("visible"))
            # Two paragraphs, karaoke word on paragraph 2 (chars 11..14).
            fake_ab._paragraphs = [
                {"index": 0, "text": "Câu một.", "charStart": 0, "charEnd": 8},
                {"index": 1, "text": "Câu hai.", "charStart": 10, "charEnd": 18},
            ]
            fake_ab._active_paragraph = 1
            fake_ab._active_char_start = 11
            fake_ab._active_char_end = 14
            fake_ab._sync_available = True
            for sig in (fake_ab.paragraphsChanged, fake_ab.activeParagraphChanged,
                        fake_ab.activeSpanChanged, fake_ab.syncAvailableChanged):
                sig.emit()
            app.processEvents()
            wait_ms(150)
            paras = ifind("readerParagraph")
            out["paragraphs"] = len(paras)
            # item_walk order is arbitrary — pair each row with ITS text child.
            out["rows"] = [
                {
                    "active": bool(p.property("isActive")),
                    # TextEdit re-serializes rich text, so the karaoke
                    # <b><font color> span surfaces as a font-weight:700
                    # style rather than a literal <b> tag.
                    "bold": bool(
                        "font-weight:700"
                        in str(
                            next(
                                (c.property("text") for c in p.childItems()
                                 if c.objectName() == "readerText"),
                                "",
                            )
                        )
                    ),
                }
                for p in paras
            ]
            active_rows = [p for p in paras if bool(p.property("isActive"))]
            out["active_rows"] = len(active_rows)
            out["active_row_opaque"] = (
                len(active_rows) == 1
                and int(active_rows[0].property("color").alpha()) == 255
            )
            if active_rows:
                QMetaObject.invokeMethod(active_rows[0], "seekHere")
                app.processEvents()
            # Snapshot: the REAL-mouse checks below keep appending to
            # fake_ab.hits — without a copy they'd leak into this list.
            out["hits"] = list(fake_ab.hits)

            # One-tap chapter copy: header button → audiobook.copyChapter.
            copy_btn = afind("readerCopyButton")
            out["copy_button_found"] = len(copy_btn)
            out["copy_button_visible"] = (
                bool(copy_btn) and bool(copy_btn[0].property("visible"))
            )
            if copy_btn:
                QMetaObject.invokeMethod(copy_btn[0], "click")
                app.processEvents()
            out["copy_chapter_hit"] = fake_ab.hits[-1:] == [["copyChapter"]]

            # ── Select/copy without editing: the transcript must be a
            # read-only, mouse-selectable TextEdit. Clean REAL clicks still
            # seek (guards the MouseArea → TapHandler swap), a REAL drag
            # selects, copy() reaches the clipboard, typed keys change
            # nothing, and the focused paragraph never shadows the
            # transport shortcuts.
            from PySide6.QtCore import QPoint, QPointF
            from PySide6.QtGui import QGuiApplication
            from PySide6.QtTest import QTest
            from PySide6.QtCore import Qt

            rows = ifind("readerParagraph")

            def text_child(row):
                return next(
                    (c for c in row.childItems() if c.objectName() == "readerText"),
                    None,
                )

            first_row, first_text = None, None
            for r in rows:
                t = text_child(r)
                if t is not None and "Câu một" in str(t.property("text")):
                    first_row, first_text = r, t
                    break
            out["select_by_mouse"] = bool(first_text.property("selectByMouse"))
            out["read_only"] = bool(first_text.property("readOnly"))

            def row_point(fx, fy=0.5):
                scene = first_row.mapToScene(
                    QPointF(first_row.width() * fx, first_row.height() * fy)
                )
                return QPoint(int(scene.x()), int(scene.y()))

            def text_point(fx, fy=0.5):
                # Points INSIDE the text editor (it is inset by its margins).
                # Clamp x to ≥1px so fx=0 stays inside the item; a position
                # left of the first glyph maps to cursor offset 0.
                scene = first_text.mapToScene(
                    QPointF(max(1.0, first_text.width() * fx),
                            first_text.height() * fy)
                )
                return QPoint(int(scene.x()), int(scene.y()))

            # Clean REAL click mid-paragraph: still seeks.
            before = len(fake_ab.hits)
            QTest.mouseClick(window, Qt.MouseButton.LeftButton,
                             Qt.KeyboardModifier.NoModifier, row_point(0.5))
            app.processEvents()
            out["click_seek"] = fake_ab.hits[before:] == [["seekToParagraph", 0]]

            # REAL drag across the paragraph: selects the text.
            QTest.mousePress(window, Qt.MouseButton.LeftButton,
                             Qt.KeyboardModifier.NoModifier, text_point(0.0))
            QTest.mouseMove(window, text_point(0.98))
            QTest.mouseRelease(window, Qt.MouseButton.LeftButton,
                               Qt.KeyboardModifier.NoModifier, text_point(0.98))
            app.processEvents()
            out["active_focus_after_drag"] = bool(first_text.property("activeFocus"))
            out["drag_selected"] = str(first_text.property("selectedText"))
            QGuiApplication.clipboard().clear()
            QMetaObject.invokeMethod(first_text, "copy")
            app.processEvents()
            out["clipboard_after_copy"] = QGuiApplication.clipboard().text()

            # Typed keys land nowhere (readOnly); Space/← still reach the
            # window shortcuts despite the paragraph holding focus.
            # (keyClicks is QWidget-only; QWindow takes per-key clicks.)
            for ch in "ZZ":
                QTest.keyClick(window, Qt.Key(ord(ch)))
            app.processEvents()
            out["text_unchanged_after_keys"] = (
                "ZZ" not in str(first_text.property("text"))
            )
            fake_ab._player_state = "playing"
            fake_ab.playerStateChanged.emit()
            app.processEvents()
            before = len(fake_ab.hits)
            QTest.keyClick(window, Qt.Key.Key_Space)
            app.processEvents()
            QTest.keyClick(window, Qt.Key.Key_Left)
            app.processEvents()
            out["transport_hits_while_focused"] = fake_ab.hits[before:]
            results["ab_dock_reader"] = out

            # Selecting a format item in audiobookExportMenu + accepting exportAllDialog
            # routes to audiobook.exportAudiobook(path, mode) and resets pendingExportFormat.
            # Run at the end of ab_group_a so FolderDialog.open() cannot steal focus
            # from ab_dock_reader's real-mouse drag test.
            fake_ab.hits = []
            export_menu = afind("audiobookExportMenu")[0]
            export_dialog = afind("exportAllDialog")[0]
            export_dialog.setProperty("options", 0x00000004)  # DontUseNativeDialog offscreen
            QMetaObject.invokeMethod(afind("exportAllButton")[0], "click")
            app.processEvents()
            results["ab_export_url"]["export_menu_opened"] = bool(export_menu.property("opened"))
            results["ab_export_url"]["export_menu_items"] = [
                str(afind(name)[0].property("text"))
                for name in (
                    "exportEpub3MenuItem",
                    "exportM4bMenuItem",
                    "exportMp3MenuItem",
                    "exportWavMenuItem",
                )
            ]
            QMetaObject.invokeMethod(afind("exportEpub3MenuItem")[0], "click")
            app.processEvents()
            results["ab_export_url"]["pending_after_epub3_pick"] = str(
                ab_tab.property("pendingExportFormat")
            )
            QMetaObject.invokeMethod(
                ab_tab, "exportAllTo",
                Q_ARG("QVariant", QUrl("file:///home/u/BooksReader%20Out")),
            )
            export_dialog.close()
            app.processEvents()
            QMetaObject.invokeMethod(afind("exportM4bMenuItem")[0], "click")
            app.processEvents()
            QMetaObject.invokeMethod(
                ab_tab, "exportAllTo",
                Q_ARG("QVariant", QUrl("file:///home/u/M4B%20Out")),
            )
            export_dialog.close()
            app.processEvents()
            QMetaObject.invokeMethod(
                ab_tab, "exportAllTo",
                Q_ARG("QVariant", QUrl("file:///home/u/Compat%20Out")),
            )
            export_menu.close()
            app.processEvents()
            results["ab_export_url"]["menu_export_hits"] = [list(h) for h in fake_ab.hits]

        elif scenario == "ab_group_b":
            from PySide6.QtCore import QMetaObject

            # Book open + chapter current (same setup as ab_book, trimmed).
            fake_ab._books = [{
                "id": "abc123", "title": "Sách thử nghiệm",
                "author": "Tác Giả A", "chapterCount": 3,
            }]
            fake_ab._current_book_id = "abc123"
            fake_ab._current_book_title = "Sách thử nghiệm"
            fake_ab._chapters = [
                {"index": 0, "title": "Chương một", "chars": 61, "status": "ready",
                 "error": "", "current": True, "ready": True},
            ]
            fake_ab._current_chapter = 0
            for sig in (fake_ab.booksChanged, fake_ab.currentBookIdChanged,
                        fake_ab.chaptersChanged, fake_ab.currentChapterChanged):
                sig.emit()
            app.processEvents()

            wv = afind("chapterWaveform")[0]

            # No envelope yet → the transport shows no waveform row.
            out["hidden_without_envelope"] = not wv.property("visible")

            # Playing with an envelope: visible, mirrors every binding, seekable.
            fake_ab.chapterEnvelope = [0.3, 0.8, 1.0, 0.55, 0.2]
            fake_ab._player_state = "playing"
            fake_ab._duration_ms = 100_000
            fake_ab._position_ms = 25_000
            for sig in (fake_ab.chapterEnvelopeChanged, fake_ab.playerStateChanged,
                        fake_ab.durationMsChanged, fake_ab.positionMsChanged):
                sig.emit()
            app.processEvents()
            out["visible_with_envelope"] = bool(wv.property("visible"))
            out["bucket_count"] = int(wv.property("bucketCount"))
            out["position_bound"] = float(wv.property("position"))
            out["duration_bound"] = int(wv.property("durationMs"))
            out["active_while_playing"] = bool(wv.property("active"))
            out["seekable_while_playing"] = bool(wv.property("seekable"))

            # seekRequested (the widget's click path) routes to audiobook.seek.
            before = len(fake_ab.hits)
            QMetaObject.invokeMethod(
                wv, "seekRequested", Q_ARG("double", 0.5)
            )
            app.processEvents()
            seeks = [h for h in fake_ab.hits[before:] if h[0] == "seek"]
            out["seek_routed"] = seeks == [["seek", 50_000]]

            # REAL mouse path: a click on the canvas at ~40% width must seek to
            # 40% of the duration (guards the handler-scoped `mouse` usage).
            from PySide6.QtCore import QPoint, QPointF, Qt
            from PySide6.QtQuick import QQuickItem
            from PySide6.QtTest import QTest

            # findChildren(QObject) yields untyped wrappers (no width/mapToScene);
            # the QQuickItem-typed lookup gives the real geometry API.
            wv_item = next(
                o for o in ab_tab.findChildren(QQuickItem)
                if o.objectName() == "chapterWaveform"
            )

            def widget_point(fraction, local_y=10.0):
                scene = wv_item.mapToScene(
                    QPointF(wv_item.width() * fraction, local_y)
                )
                return QPoint(int(scene.x()), int(scene.y()))

            before = len(fake_ab.hits)
            QTest.mouseClick(
                window, Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier, widget_point(0.4),
            )
            app.processEvents()
            seeks = [h for h in fake_ab.hits[before:] if h[0] == "seek"]
            # 40% of the widget width maps to ~40% of the chapter (a sub-1%
            # inset from the canvas margins); exact mapping is pinned by the
            # seekRequested assertion above — here it's the MOUSE path that
            # must deliver.
            out["click_seek_routed"] = (
                len(seeks) == 1
                and abs(seeks[0][1] - 40_000) <= 1_000
            )

            # Drag scrubbing: press at 10%, drag to 70%, release — the LAST seek
            # lands at the release point.
            p_start, p_end = widget_point(0.1), widget_point(0.7)
            before = len(fake_ab.hits)
            QTest.mousePress(
                window, Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier, p_start,
            )
            QTest.mouseMove(window, p_end)
            QTest.mouseRelease(
                window, Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier, p_end,
            )
            app.processEvents()
            seeks = [h for h in fake_ab.hits[before:] if h[0] == "seek"]
            out["drag_scrub_final"] = (
                bool(seeks)
                and abs(seeks[-1][1] - 70_000) <= 1_000
            )

            # Paused: overview stays with the playhead, still seekable; stopped
            # hides the playhead glow but the shape remains (envelope present).
            fake_ab._player_state = "paused"
            fake_ab.playerStateChanged.emit()
            app.processEvents()
            out["seekable_while_paused"] = bool(wv.property("seekable"))
            fake_ab._player_state = "stopped"
            fake_ab.playerStateChanged.emit()
            app.processEvents()
            out["inactive_when_stopped"] = not wv.property("active")
            out["visible_when_stopped"] = bool(wv.property("visible"))

            results["ab_waveform"] = out
            out = {"scenario": "ab_render_progress"}
            fake_ab.hits = []
            fake_ab._player_state = "stopped"
            fake_ab.playerStateChanged.emit()
            fake_ab.chapterEnvelope = []
            fake_ab._rendering_index = -1
            fake_ab._render_progress = 0.0
            fake_ab._render_eta_ms = -1
            fake_ab._render_all_total = 0
            fake_ab._render_all_done = 0
            for _sig in (fake_ab.renderingIndexChanged, fake_ab.renderProgressChanged,
                         fake_ab.renderEtaMsChanged, fake_ab.renderAllTotalChanged,
                         fake_ab.renderAllDoneChanged):
                _sig.emit()
            app.processEvents()
            from PySide6.QtCore import QMetaObject

            # 12-chapter book, chapter index 9 rendering at 42% — index 9 sits
            # well below the fold (list starts ~y500 in a 740px window), so the
            # on-screen assertions prove the auto-scroll, not just placement.
            fake_ab._books = [{
                "id": "abc123", "title": "Sách thử nghiệm",
                "author": "Tác Giả A", "chapterCount": 12,
            }]
            fake_ab._current_book_id = "abc123"
            fake_ab._current_book_title = "Sách thử nghiệm"
            fake_ab._current_book_author = "Tác Giả A"
            fake_ab._chapters = [
                {"index": i, "title": f"Chương {i + 1}", "chars": 4200,
                 "status": "rendering" if i == 9 else ("ready" if i < 9 else "pending"),
                 "error": "", "current": i == 9, "ready": i < 9}
                for i in range(12)
            ]
            fake_ab._current_chapter = 9
            fake_ab._rendering_index = 9
            fake_ab._render_progress = 0.42
            for sig in (fake_ab.booksChanged, fake_ab.currentBookIdChanged,
                        fake_ab.currentBookTitleChanged, fake_ab.currentBookAuthorChanged,
                        fake_ab.chaptersChanged, fake_ab.currentChapterChanged,
                        fake_ab.renderingIndexChanged, fake_ab.renderProgressChanged):
                sig.emit()
            app.processEvents()
            wait_ms(200)

            def scene_y(item):
                return item.mapToItem(window.property("contentItem"), 0, 0).y()

            # "On screen" = inside the CHAPTER LIST viewport — the band the
            # app's positionViewAtIndex(Contain) actually scrolls into. Offscreen
            # font metrics differ per OS and can push the whole list below the
            # fixed 1120x740 window fold on CI; the list-viewport contract is
            # the font-stable one (and the one the QML controls).
            chapter_list = ifind("chapterList")[0]

            def list_y(item):
                return item.mapToItem(chapter_list, 0, 0).y()

            # Inline per-chapter progress: exactly one visible bar, on the
            # rendering row, reflecting the live fraction.
            bars = [b for b in ifind("chapterProgressBar") if b.property("visible")]
            out["inline_bars_visible"] = len(bars)
            out["inline_bar_value"] = round(float(bars[0].property("value")), 2) if bars else None
            out["inline_bar_on_screen"] = (
                bool(bars) and 0 <= list_y(bars[0]) < chapter_list.height()
            )
            # Inline stop: exactly one visible, on the rendering row, and it
            # routes to cancelRender.
            stops = [s for s in ifind("chapterStopButton") if s.property("visible")]
            out["stop_buttons_visible"] = len(stops)
            out["stop_on_screen"] = (
                bool(stops) and 0 <= list_y(stops[0]) < chapter_list.height()
            )
            if stops:
                QMetaObject.invokeMethod(stops[0], "click")
                app.processEvents()
            # Global row: visible and placed ABOVE the chapter list now.
            gbar = ifind("renderProgressBar")
            out["global_row_visible"] = len(gbar) == 1 and bool(gbar[0].property("visible"))
            out["global_above_list"] = (
                len(gbar) == 1 and scene_y(gbar[0]) < scene_y(afind("chapterList")[0])
            )
            out["global_bar_value"] = round(float(gbar[0].property("value")), 2)
            # Task 6.1: AudiobookTab migrated renderProgressBar &
            # chapterProgressBar to AppProgressBar with gated indeterminateRunning.
            out["global_bar_is_app_progress_bar"] = (
                len(gbar) == 1 and gbar[0].property("indeterminateRunning") is not None
            )
            out["inline_bar_is_app_progress_bar"] = (
                bool(bars) and bars[0].property("indeterminateRunning") is not None
            )
            out["global_indet_running_determinate"] = bool(
                gbar[0].property("indeterminateRunning")
            )
            out["inline_indet_running_determinate"] = bool(
                bars[0].property("indeterminateRunning")
            )
            fake_ab._render_progress = 0.0
            fake_ab.renderProgressChanged.emit()
            app.processEvents()
            out["global_indet_running_indeterminate"] = bool(
                gbar[0].property("indeterminateRunning")
            )
            out["inline_indet_running_indeterminate"] = bool(
                bars[0].property("indeterminateRunning")
            )
            # Rendering row's render button must be hidden (replaced by stop);
            # other pending rows keep theirs (but disabled while busy).
            render_btns = [b for b in ifind("chapterRenderButton") if b.property("visible")]
            out["render_buttons_visible"] = len(render_btns)
            # Cancelled/idle reset: everything retreats and hidden indeterminate
            # bars stop animating.
            fake_ab._rendering_index = -1
            fake_ab._render_progress = 0.0
            fake_ab._chapters[9]["status"] = "pending"
            fake_ab._chapters[9]["current"] = False
            fake_ab.renderingIndexChanged.emit()
            fake_ab.renderProgressChanged.emit()
            fake_ab.chaptersChanged.emit()
            app.processEvents()
            out["idle_inline_bars"] = len([b for b in ifind("chapterProgressBar")
                                           if b.property("visible")])
            out["idle_stop_buttons"] = len([s for s in ifind("chapterStopButton")
                                            if s.property("visible")])
            out["idle_global_visible"] = len([b for b in ifind("renderProgressBar")
                                              if b.property("visible")])
            out["idle_global_indet_running"] = any(
                bool(b.property("indeterminateRunning")) for b in ifind("renderProgressBar")
            )
            out["idle_inline_indet_running"] = any(
                bool(b.property("indeterminateRunning")) for b in ifind("chapterProgressBar")
            )
            out["hits"] = fake_ab.hits

            # Row-level model (perf 6.4): a status update elsewhere in the
            # book keeps the list scrolled where it was and keeps every
            # delegate — only the changed row's data moves.
            from shiboken6 import Shiboken

            def row_ptrs():
                return {Shiboken.getCppPointer(r)[0] for r in ifind("chapterRow")}

            chapter_list.setProperty("contentY", 120.0)
            wait_ms(100)
            y_before = float(chapter_list.property("contentY"))
            rows_before = row_ptrs()
            fake_ab._chapters[10]["status"] = "failed"
            fake_ab._chapters[10]["error"] = "engine exploded"
            fake_ab.chaptersChanged.emit()
            wait_ms(100)
            out["scroll_before"] = y_before
            out["scroll_after_status"] = float(chapter_list.property("contentY"))
            out["delegates_kept"] = bool(rows_before) and row_ptrs() == rows_before
            out["model_row_status"] = fake_ab.chapterModel.get(10)["status"]

            results["ab_render_progress"] = out
            out = {"scenario": "ab_interact"}
            fake_ab.hits = []
            fake_ab._player_state = "stopped"
            fake_ab.playerStateChanged.emit()
            fake_ab.chapterEnvelope = []
            fake_ab._rendering_index = -1
            fake_ab._render_progress = 0.0
            fake_ab._render_eta_ms = -1
            fake_ab._render_all_total = 0
            fake_ab._render_all_done = 0
            for _sig in (fake_ab.renderingIndexChanged, fake_ab.renderProgressChanged,
                         fake_ab.renderEtaMsChanged, fake_ab.renderAllTotalChanged,
                         fake_ab.renderAllDoneChanged):
                _sig.emit()
            app.processEvents()
            from PySide6.QtCore import QMetaObject, Q_ARG

            fake_ab._books = [{
                "id": "abc123", "title": "Sách thử nghiệm",
                "author": "Tác Giả A", "chapterCount": 2,
            }]
            fake_ab._current_book_id = "abc123"
            fake_ab._current_book_title = "Sách thử nghiệm"
            fake_ab._current_book_author = "Tác Giả A"
            fake_ab._chapters = [
                {"index": 0, "title": "Chương một", "chars": 61, "status": "ready",
                 "error": "", "current": False, "ready": True},
                {"index": 1, "title": "Chương hai", "chars": 95, "status": "pending",
                 "error": "", "current": False, "ready": False},
            ]
            fake_ab._current_chapter = 0
            for sig in (fake_ab.booksChanged, fake_ab.currentBookIdChanged,
                        fake_ab.currentBookTitleChanged, fake_ab.currentBookAuthorChanged,
                        fake_ab.chaptersChanged, fake_ab.currentChapterChanged):
                sig.emit()
            app.processEvents()
            # Click a chapter row → playChapter(index). item_walk order is
            # arbitrary, so pick the delegate whose model index is 1.
            def model_index(item):
                md = item.property("modelData")
                return int(md.get("index", -1)) if isinstance(md, dict) else -1

            # ListView builds delegates on a polish pass, which one
            # processEvents() does not guarantee on a loaded host — poll.
            target = None
            for _ in range(40):
                rows = ifind("chapterRow")
                target = next((r for r in rows if model_index(r) == 1), None)
                if target is not None:
                    break
                wait_ms(50)
            out["rows"] = len(rows)
            out["target_found"] = target is not None
            if target is not None:
                QMetaObject.invokeMethod(target, "playRow")
                app.processEvents()
            # Play/pause button: state paused → resume path
            fake_ab._player_state = "paused"
            fake_ab.playerStateChanged.emit()
            app.processEvents()
            QMetaObject.invokeMethod(afind("playPauseButton")[0], "click")
            app.processEvents()
            # Render the pending chapter via its inline button (the READY row's
            # button is hidden — pick a visible one). Only rows of THIS model:
            # a previous scenario's longer chapter list can leave delegates
            # (e.g. index 11) alive until their deferred delete runs.
            def row_index(item):
                while item is not None and item.objectName() != "chapterRow":
                    item = item.parentItem()
                return model_index(item) if item is not None else -1

            btns = [b for b in ifind("chapterRenderButton")
                    if b.property("visible") and row_index(b) == 1]
            out["render_btns"] = len(btns)
            if btns:
                QMetaObject.invokeMethod(btns[0], "click")
                app.processEvents()
            # Toggle auto-advance off (click, like every other control here —
            # `toggle` is not reliably invokable through the metaobject).
            QMetaObject.invokeMethod(afind("autoAdvanceToggle")[0], "click")
            app.processEvents()
            out["auto_advance_after"] = fake_ab.autoAdvance
            out["hits"] = fake_ab.hits

            results["ab_interact"] = out
            out = {"scenario": "ab_render_all"}
            fake_ab.hits = []
            fake_ab._player_state = "stopped"
            fake_ab.playerStateChanged.emit()
            fake_ab.chapterEnvelope = []
            fake_ab._rendering_index = -1
            fake_ab._render_progress = 0.0
            fake_ab._render_eta_ms = -1
            fake_ab._render_all_total = 0
            fake_ab._render_all_done = 0
            for _sig in (fake_ab.renderingIndexChanged, fake_ab.renderProgressChanged,
                         fake_ab.renderEtaMsChanged, fake_ab.renderAllTotalChanged,
                         fake_ab.renderAllDoneChanged):
                _sig.emit()
            app.processEvents()
            fake_ab._books = [{
                "id": "abc123", "title": "Sách thử nghiệm",
                "author": "Tác Giả A", "chapterCount": 6,
            }]
            fake_ab._current_book_id = "abc123"
            fake_ab._current_book_title = "Sách thử nghiệm"
            fake_ab._current_book_author = "Tác Giả A"
            fake_ab._chapters = [
                {"index": i, "title": f"Chương {i + 1}", "chars": 900,
                 "status": "ready" if i < 2 else "pending",
                 "error": "", "current": i == 2, "ready": i < 2}
                for i in range(6)
            ]
            fake_ab._current_chapter = 2
            fake_ab._rendering_index = 2
            fake_ab._render_progress = 0.4
            fake_ab._render_eta_ms = 80_000
            fake_ab._render_all_total = 5
            fake_ab._render_all_done = 2
            for sig in (fake_ab.booksChanged, fake_ab.currentBookIdChanged,
                        fake_ab.currentBookTitleChanged, fake_ab.currentBookAuthorChanged,
                        fake_ab.chaptersChanged, fake_ab.currentChapterChanged,
                        fake_ab.renderingIndexChanged, fake_ab.renderProgressChanged,
                        fake_ab.renderEtaMsChanged, fake_ab.renderAllTotalChanged,
                        fake_ab.renderAllDoneChanged):
                sig.emit()
            app.processEvents()
            rows = ifind("renderAllRow")
            out["row_found"] = len(rows)
            out["row_visible"] = len(rows) == 1 and bool(rows[0].property("visible"))
            bars = ifind("renderAllProgressBar")
            out["bar_value"] = round(float(bars[0].property("value")), 2) if bars else None
            out["bar_is_app_progress_bar"] = (
                bool(bars) and bars[0].property("indeterminateRunning") is not None
            )
            out["bar_indet_running"] = (
                bool(bars[0].property("indeterminateRunning")) if bars else None
            )
            out["label_text"] = str(ifind("renderAllProgressLabel")[0].property("text"))
            out["eta_visible"] = bool(afind("renderEtaLabel")[0].property("visible"))
            out["eta_text"] = str(afind("renderEtaLabel")[0].property("text"))
            # Idle: the overall row retreats with the per-chapter row.
            fake_ab._rendering_index = -1
            fake_ab.renderingIndexChanged.emit()
            app.processEvents()
            out["idle_row_visible"] = len(rows) == 1 and bool(rows[0].property("visible"))
            results["ab_render_all"] = out

        QTimer.singleShot(50, app.quit)
        app.exec()
        results[scenario] = out
        # Deterministic engine teardown before the next scenario
        # reuses this process (one QGuiApplication per process).
        from vienetts_app.app import _teardown_qml

        _teardown_qml(app, engine)
        window = None
        engine = None
        gc.collect()
        app.processEvents()

    print("RESULT:" + json.dumps(results))
    """
)


def run_ab_driver(tmp_path, scenarios: list[str]) -> dict[str, dict]:
    # File-based like run_driver: `-c` blows the Windows command-line limit.
    driver_path = tmp_path / "_ab_driver.py"
    driver_path.write_text(AUDIOBOOK_DRIVER, encoding="utf-8")
    env = {
        **os.environ,
        "QT_QPA_PLATFORM": "offscreen",
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
    }
    try:
        proc = subprocess.run(
            [sys.executable, str(driver_path), str(tmp_path), ",".join(scenarios)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        pytest.fail(_timeout_failure(exc))
    assert proc.returncode == 0, proc.stderr
    (line,) = (ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT:"))
    return json.loads(line.removeprefix("RESULT:"))


class TestAudiobookTabSmoke:
    @pytest.mark.slow
    def test_shelf_dock_book_render_and_export_url(self, tmp_path) -> None:
        results = run_ab_driver(tmp_path, ["ab_group_a"])
        # FR-4.1 master–detail: no page scroll and no scroller nested in
        # another; the chapter list fills the detail card down to the dock.
        md = results["ab_master_detail"]
        assert md["page_scroll_present"] is False
        assert md["nested_1120"] == []
        assert md["nested_1280"] == []
        # Non-vacuous: the sibling scrollers were seen (reader docked at 1280).
        assert {"chapterList", "bookShelfList", "readerView"} <= set(md["scrollers"])
        card_l, card_t, card_r, card_b = md["card_box"]
        list_l, list_t, list_r, list_b = md["list_box"]
        dock_t = md["dock_box"][1]
        assert list_b - list_t >= 160, md["list_box"]
        assert 0 <= card_b - list_b <= 24, (md["card_box"], md["list_box"])
        assert 0 <= dock_t - card_b <= 24, (md["card_box"], md["dock_box"])
        # Library column beside the detail card at 1120.
        assert md["library_visible"] is True
        assert md["library_box"][2] <= card_l
        assert md["library_box"][1] <= card_t + 1
        # The player dock gets its one-row layout at 1120×740.
        assert md["dock_wide_1120"] is True
        assert md["dock_overflow_1120"] == []
        # Below 1200 px the reader stays behind the "Văn bản" toggle.
        assert md["reader_docked_1120"] is False
        assert md["reader_visible_1120"] is False
        assert md["toggle_visible_1120"] is True
        assert md["book_meta"] == "Tác Giả A · 3 chương · 1 đã tạo"
        assert md["drop_hint"] == "Kéo thả tệp .epub vào đây hoặc nhấn “Thêm EPUB…”"
        assert md["drop_hint_visible"] is True
        # Row actions name their chapter (pending + failed rows; the ready row
        # has no action).
        assert md["row_buttons"] == [
            ["chapterRenderButton", "Tạo âm thanh cho Chương 3"],
            ["chapterRenderButton", "Tạo âm thanh cho Chương hai"],
        ]
        assert min(md["chip_px"]) >= 12
        # ≥1200 px: the reader panel sits beside the chapter list, above the
        # dock, without the toggle (and without the overlay's close button).
        assert md["reader_docked_1280"] is True
        assert md["reader_visible_1280"] is True
        assert md["reader_open_flag_1280"] is False
        assert md["toggle_visible_1280"] is False
        assert md["close_visible_1280"] is False
        assert md["reader_box_1280"][0] >= md["list_box_1280"][2]
        assert md["reader_box_1280"][3] <= md["dock_box_1280"][1]
        assert md["reader_visible_back_1120"] is False

        result = results["ab_render_states"]
        assert result["missing"] == []
        assert result["shelf_empty_visible"] is True
        assert result["book_card_hidden"] is True
        assert result["nav_label_present"] is True
        assert result["dock_found"] == 1
        assert result["dock_hidden_no_book"] is True

        # Merged from ab_book: the same engine, now with a book + chapters.
        assert result["book_card_visible"] is True
        assert result["chapter_rows"] == 3
        assert result["shelf_rows"] == 1
        assert result["shelf_subtitle_idle"] == "Tác Giả A · 3 chương"
        assert result["shelf_subtitle_loading"] == "Đang mở…"
        assert result["export_idle"] == ["Xuất âm thanh", True]
        assert result["cancel_export_idle_visible"] is False
        assert result["export_busy"] == ["Đang xuất 2/3", False]
        assert result["cancel_export_busy_visible"] is True
        assert result["cancel_export_hit"] is True
        assert result["cover_image_hidden_without_url"] is True
        assert result["cover_initials_visible_without_url"] is True
        assert result["cover_image_visible_with_url"] is True
        assert result["cover_initials_hidden_with_url"] is True
        assert result["shelf_empty_hidden"] is True
        assert result["status_badges"] == 3
        assert result["error_chips"] == 1
        assert result["render_buttons"] == 2
        assert result["prev_enabled"] is False

        # Merged ab_dock + ab_reader: one engine walks no-book → loaded dock →
        # reader overlay placement → reader contents/interaction.
        result = results["ab_dock_reader"]
        dock = result["dock"]
        assert dock["dock_found"] == 1
        assert dock["dock_visible_with_book"] is True
        assert dock["dock_flush_bottom"] is True
        assert dock["dock_padded_width"] is True
        assert dock["transport_in_dock"] is True
        assert dock["reader_not_in_dock"] is True
        assert dock["reader_hidden_before"] is True
        assert dock["reader_open_after_toggle"] is True
        assert dock["reader_visible_after"] is True
        assert dock["reader_padded_width"] is True
        assert dock["reader_sits_above_dock"] is True
        assert dock["dock_still_visible"] is True
        assert dock["close_found"] == 1
        assert dock["reader_closed_after_close"] is True
        assert dock["reader_state_closed"] is True
        skin = dock["skin"]
        assert skin["prev_size"][0] >= 44 and skin["prev_size"][1] >= 44
        assert skin["next_size"][0] >= 44 and skin["next_size"][1] >= 44
        assert skin["prev_name"] == "Chương trước"
        assert skin["next_name"] == "Chương tiếp theo"
        # Larger than its neighbours, yet not a second primary.
        assert skin["play_size"][0] > skin["prev_size"][0]
        assert skin["play_size"][1] > skin["prev_size"][1]
        assert skin["play_variant"] != "primary"
        assert skin["nav_in_dock"] is True
        assert skin["toggle_in_dock"] is True
        assert skin["toggle_in_book_card"] == 0
        assert skin["prev_enabled_at_0"] is False
        assert skin["next_enabled_at_last"] is False
        assert skin["nav_hits"] == [["nextChapter"], ["prevChapter"]]
        assert skin["flag_after_click"] is False
        assert skin["checked_after_controller"] is True

        # ── reader overlay contents (moved from ab_reader) ──
        assert result["reader_hidden_before"] is True
        assert result["reader_open_after_toggle"] is True
        assert result["reader_visible_after"] is True
        assert result["paragraphs"] == 2
        rows = result["rows"]
        assert [r["active"] for r in rows].count(True) == 1
        assert all(r["bold"] == r["active"] for r in rows)
        assert result["active_rows"] == 1
        assert result["active_row_opaque"] is True
        hits = {h[0]: h[1:] for h in result["hits"]}
        assert hits["seekToParagraph"] == [1]
        assert result["copy_button_found"] == 1
        assert result["copy_button_visible"] is True
        assert result["copy_chapter_hit"] is True
        assert result["select_by_mouse"] is True
        assert result["read_only"] is True
        assert result["click_seek"] is True
        assert result["active_focus_after_drag"] is True
        assert result["drag_selected"] == "Câu một."
        assert result["clipboard_after_copy"] == "Câu một."
        assert result["text_unchanged_after_keys"] is True
        assert result["transport_hits_while_focused"] == [["pause"], ["seek", 0]]

        result = results["ab_export_url"]
        assert result["hits"] == [
            ["exportAllReady", "C:/Users/trung/Nhạc"],
            ["exportAllReady", "/home/u/VieNeuTTS Test"],
        ]
        assert result["export_menu_opened"] is True
        assert len(result["export_menu_items"]) == 4
        assert "EPUB 3" in result["export_menu_items"][0]
        assert "M4B" in result["export_menu_items"][1]
        assert "MP3" in result["export_menu_items"][2]
        assert "WAV" in result["export_menu_items"][3]
        assert result["pending_after_epub3_pick"] == "epub3"
        assert result["menu_export_hits"] == [
            ["exportAudiobook", "/home/u/BooksReader Out", "epub3"],
            ["exportAudiobook", "/home/u/M4B Out", "m4b"],
            ["exportAllReady", "/home/u/Compat Out"],
        ]

    @pytest.mark.slow
    def test_waveform_render_progress_interactions_and_render_all(self, tmp_path) -> None:
        results = run_ab_driver(tmp_path, ["ab_group_b"])
        result = results["ab_waveform"]
        assert result["hidden_without_envelope"] is True
        assert result["visible_with_envelope"] is True
        assert result["bucket_count"] == 5
        assert result["position_bound"] == pytest.approx(0.25)
        assert result["duration_bound"] == 100_000
        assert result["active_while_playing"] is True
        assert result["seekable_while_playing"] is True
        assert result["seek_routed"] is True
        assert result["click_seek_routed"] is True
        assert result["drag_scrub_final"] is True
        assert result["seekable_while_paused"] is True
        assert result["inactive_when_stopped"] is True
        assert result["visible_when_stopped"] is True

        result = results["ab_render_progress"]
        # Row-level chapter model: a status update keeps scroll + delegates.
        assert result["scroll_before"] > 0
        assert result["scroll_after_status"] == result["scroll_before"]
        assert result["delegates_kept"] is True
        assert result["model_row_status"] == "failed"
        assert result["inline_bars_visible"] == 1
        assert result["inline_bar_value"] == pytest.approx(0.42, abs=0.01)
        assert result["inline_bar_on_screen"] is True
        assert result["stop_buttons_visible"] == 1
        assert result["stop_on_screen"] is True
        hits = {h[0]: h[1:] for h in result["hits"]}
        assert hits["cancelRender"] == []
        assert result["global_row_visible"] is True
        assert result["global_above_list"] is True
        assert result["global_bar_value"] == pytest.approx(0.42, abs=0.01)
        assert result["render_buttons_visible"] == 2
        assert result["idle_inline_bars"] == 0
        assert result["idle_stop_buttons"] == 0
        assert result["idle_global_visible"] == 0
        # Task 6.1: AudiobookTab progress bars are AppProgressBar instances
        # with visibility- and indeterminate-gated animations.
        assert result["global_bar_is_app_progress_bar"] is True
        assert result["inline_bar_is_app_progress_bar"] is True
        assert result["global_indet_running_determinate"] is False
        assert result["inline_indet_running_determinate"] is False
        assert result["global_indet_running_indeterminate"] is True
        assert result["inline_indet_running_indeterminate"] is True
        assert result["idle_global_indet_running"] is False
        assert result["idle_inline_indet_running"] is False

        result = results["ab_interact"]
        assert result["target_found"] is True
        hits = {h[0]: h[1:] for h in result["hits"]}
        assert hits["playChapter"] == [1]
        assert hits["resume"] == []
        assert hits["renderChapter"] == [1]
        assert result["auto_advance_after"] is False

        result = results["ab_render_all"]
        assert result["row_found"] == 1
        assert result["row_visible"] is True
        assert result["bar_value"] == pytest.approx(0.4, abs=0.01)
        assert result["bar_is_app_progress_bar"] is True
        assert result["bar_indet_running"] is False
        assert result["label_text"] == "Tổng: 2/5 chương"
        assert result["eta_visible"] is True
        assert result["eta_text"] == "còn ~1:20"
        assert result["idle_row_visible"] is False
