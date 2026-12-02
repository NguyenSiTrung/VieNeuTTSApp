"""AppController: QML-facing app state — catalog, synthesis, voice ops, settings.

Every dependency is injectable (data_dir, engine/worker factories, catalog,
saved-names functions, stream-playback factory); construction must NOT create
the worker or initialize the engine (NFR-3.1). Fakes stand in for both — no
vieneu model, no QThread. Streaming tests run the REAL StreamPlaybackController
against FakeSinks (fake at the audio seam, per project testing pattern).
"""

import importlib.machinery
import importlib.util
import json
import os
import re
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile as sf

pytest.importorskip("PySide6")

from PySide6.QtCore import QCoreApplication, QObject, QStandardPaths, Qt, Signal  # noqa: E402

from vienetts_app.core import (
    ai_models,  # noqa: E402
    engine_profiles,  # noqa: E402
    qwen_runtime_manifest,  # noqa: E402
)
from vienetts_app.core.artifacts import SynthesisArtifact  # noqa: E402
from vienetts_app.core.audio import read_wav, write_wav_file  # noqa: E402
from vienetts_app.core.cuda_runtime import (  # noqa: E402
    CudaRuntimeLocation,
    CudaRuntimeStatus,
    LocalCudaRuntime,
)
from vienetts_app.core.detector import CudaDriverProbe, HardwareInfo  # noqa: E402
from vienetts_app.core.engine import (  # noqa: E402
    FETCH_MODELS_COMMAND,
    MODELS_MISSING_MARKER,
)
from vienetts_app.core.engine_profiles import (  # noqa: E402
    QWEN_BASE,
    QWEN_CUSTOM,
    VIENEU,
)
from vienetts_app.core.jobs import JobChunk, JobProgress, JobTerminal, SynthesisJob
from vienetts_app.core.models import TTSRequest, VoiceOp, WarmupOp  # noqa: E402
from vienetts_app.core.performance import PerformanceRecorder  # noqa: E402
from vienetts_app.core.qwen_model_manager import QwenModelStatus  # noqa: E402
from vienetts_app.core.qwen_protocol import RUNTIME_INCOMPLETE_CODE  # noqa: E402
from vienetts_app.core.qwen_runtime import QwenRuntimeStatus  # noqa: E402
from vienetts_app.core.voice_profiles import CloneProfile, ClonePrompt  # noqa: E402
from vienetts_app.ui.bg_ops import run_sync  # noqa: E402
from vienetts_app.ui.controller import (  # noqa: E402
    AUDITION_SAMPLE_TEXTS,
    GENERATE_CHAR_LIMIT,
    AppController,
    audition_sample_text,
    resolve_profile_device,
)
from vienetts_app.ui.stream_playback import StreamPlaybackController  # noqa: E402
from vienetts_app.workers.inference_worker import CANCELLED_MESSAGE  # noqa: E402

# The REAL message shape the engine raises at its lazy-init site
# (core.engine._models_missing_message): marker prefix + fetch hint. The
# worker error signal carries only this plain string across the thread.
MODELS_MISSING_MESSAGE = (
    f"{MODELS_MISSING_MARKER}: the TTS model files were not found in the local "
    f"Hugging Face cache (missing). Fetch the offline bundle once with "
    f"`{FETCH_MODELS_COMMAND}`."
)


def wait_until(cond, timeout: float = 5.0, interval: float = 0.01) -> bool:
    app = QCoreApplication.instance()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        if app is not None:
            app.processEvents()
        time.sleep(interval)
    return False


def make_artifact(path: Path, job_id: str, samples: int = 480) -> SynthesisArtifact:
    write_wav_file(np.full(samples, 0.25, dtype=np.float32), path)
    return SynthesisArtifact(
        job_id=job_id,
        path=path,
        sample_rate=48_000,
        samples=samples,
        duration_ms=samples * 1000 // 48_000,
    )


class FakeEngine:
    """Stands in for TTSEngine — records kwargs and calls, returns silence."""

    def __init__(self, **kwargs: Any) -> None:
        self.init_kwargs = kwargs
        self.backend = kwargs.get("backend", "auto")
        self.sample_rate = 48_000
        self.closed = False
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def infer(self, text, voice=None, temperature=None, **kw) -> np.ndarray:
        self.calls.append(("infer", {"text": text, "voice": voice, "temperature": temperature}))
        return np.zeros(48_000, dtype=np.float32)

    def add_voice(self, name, ref_clip, *, denoise=True, save=False) -> str:
        self.calls.append(("add_voice", {"name": name, "denoise": denoise}))
        return name

    def remove_voice(self, name, *, save=False) -> None:
        self.calls.append(("remove_voice", {"name": name}))

    def denoise(self, clip_path, out_path=None, max_seconds=None):
        self.calls.append(("denoise", {"clip_path": str(clip_path)}))
        return np.full(44_100, 0.5, dtype=np.float32), 44_100

    def persist_voices(self) -> Path:
        self.calls.append(("persist_voices", {}))
        return Path("/fake/voices.json")

    def close(self) -> None:
        self.closed = True


class FakeWorker(QObject):
    """Tagged signal surface of InferenceWorker; records submissions."""

    progress = Signal(object)  # JobProgress
    chunk_ready = Signal(object)  # JobChunk
    terminal = Signal(object)  # JobTerminal

    def __init__(self, engine: Any) -> None:
        super().__init__()
        self.engine = engine
        self.submitted: list[Any] = []
        self.cancelled_job_ids: list[str] = []
        self.cancelled_owners: list[str] = []
        self.stopped = False
        self.started = False
        self.pending_work = False
        self.stop_budgets: list[int] = []
        self.running = False
        self._terminalized: set[str] = set()

    def start(self) -> None:
        self.started = True

    def submit(self, job: Any) -> bool:
        self.submitted.append(job)
        return True

    def cancel_job(self, job_id: str) -> bool:
        self.cancelled_job_ids.append(job_id)
        return True

    def cancel_owner(self, owner: str) -> int:
        self.cancelled_owners.append(owner)
        return 0

    def stop(self, timeout_ms: int = 5000) -> None:
        self.stopped = True
        self.stop_budgets.append(timeout_ms)
        # The real worker's stop contract terminalizes every still-admitted
        # job as cancelled; the controller's foreground tracking relies on
        # those signals to release a job the teardown orphaned.
        for job in self.submitted:
            if job.id not in self._terminalized:
                self._terminalized.add(job.id)
                self.terminal.emit(
                    JobTerminal(
                        job_id=job.id,
                        owner=getattr(job, "owner", "text"),  # type: ignore[arg-type]
                        state="cancelled",
                    )
                )

    def isRunning(self) -> bool:
        # Tests flip `running` (or rebind this method) to model a thread
        # stuck inside a non-cancellable SDK call.
        return self.running

    def has_pending_work(self) -> bool:
        # Task 5.1 profile-switch gate: settable so a test can model work the
        # controller never submitted itself (batch/audiobook owners).
        return self.pending_work

    # -- tagged-emit conveniences (the worker tags by submitted job) --------
    def progress_last(self, done: int, total: int, stage: str = "synthesizing") -> None:
        job = self.submitted[-1]
        self.progress.emit(JobProgress(job.id, done=done, total=total, stage=stage))

    def chunk_last(self, samples: Any) -> None:
        job = self.submitted[-1]
        array = np.asarray(samples, dtype=np.float32)
        self.chunk_ready.emit(
            JobChunk(job.id, sample_count=int(array.size), peak=float(np.max(np.abs(array))))
        )

    def complete_last(self, value: Any, owner: str = "text") -> None:
        job = self.submitted[-1]
        self._terminalized.add(job.id)
        self.terminal.emit(
            JobTerminal(job_id=job.id, owner=owner, state="completed", value=value)  # type: ignore[arg-type]
        )

    def fail_last(self, message: str, owner: str = "text") -> None:
        job = self.submitted[-1]
        self._terminalized.add(job.id)
        if message == CANCELLED_MESSAGE:
            self.terminal.emit(
                JobTerminal(job_id=job.id, owner=owner, state="cancelled")  # type: ignore[arg-type]
            )
        else:
            self.terminal.emit(
                JobTerminal(job_id=job.id, owner=owner, state="failed", error=message)  # type: ignore[arg-type]
            )


class FakeSink:
    """QAudioSink duck-type per StreamPlaybackController's fake-sink contract.

    Records the call sequence; keeps a reference to the io device handed to
    start() so tests can drain buffered bytes. ``state()`` returns plain
    enum-name strings (name-mapped controller, not import-coupled).
    """

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.device: Any | None = None
        self._state = "StoppedState"

    def start(self, device) -> None:
        self.calls.append("start")
        self.device = device
        self._state = "ActiveState"

    def stop(self) -> None:
        self.calls.append("stop")
        self._state = "StoppedState"

    def state(self) -> str:
        return self._state


class FailingSinkFactory:
    """Sink factory that always raises — simulates no audio backend."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, _fmt) -> FakeSink:
        self.calls += 1
        msg = "no audio device"
        raise RuntimeError(msg)


def make_stream_playback(sink: FakeSink) -> StreamPlaybackController:
    """Real StreamPlaybackController wired to one shared FakeSink."""

    def sink_factory(_fmt):
        return sink

    return StreamPlaybackController(sink_factory=sink_factory)


class FakeFilePlayback(QObject):
    """PlaybackController stand-in for the temp-file replay path.

    Plain attributes suffice — AppController only getattrs play/stop/
    finished/errorText off the attached player — except the SIGNALS it
    connects to, which must be real: finished/errorTextChanged (replay
    lifecycle) and positionChanged/durationChanged (playhead feed).
    """

    finished = Signal()
    errorTextChanged = Signal()
    positionChanged = Signal(int)
    durationChanged = Signal(int)

    def __init__(self) -> None:
        super().__init__()
        self.played: list[str] = []
        self.stops = 0
        self.errorText = ""
        self.on_released = None
        self.sourcePath = ""

    def play(self, path, on_released=None) -> None:
        self.played.append(str(path))
        self.sourcePath = str(path)
        self.on_released = on_released

    def stop(self) -> None:
        self.stops += 1
        self.sourcePath = ""


def fake_catalog() -> list[dict[str, str]]:
    return [
        {
            "name": "Minh Đức",
            "description": "Nam · Bắc · Phong cách tin tức",
            "gender": "male",
            "style": "tin_tuc",
        },
        {
            "name": "Hà Vy",
            "description": "Nữ · Trung · Phong cách tự nhiên",
            "gender": "female",
            "style": "tu_nhien",
        },
        {
            "name": "Thái Sơn",
            "description": "Nam · Nam · Phong cách kể chuyện",
            "gender": "male",
            "style": "doc_truyen",
        },
        {"name": "Weird", "description": "no region tokens here", "gender": "", "style": ""},
    ]


class Harness:
    def __init__(
        self,
        tmp_path: Path,
        catalog=None,
        saved=None,
        performance_recorder: PerformanceRecorder | None = None,
    ) -> None:
        self.tmp_path = tmp_path
        self.engines: list[FakeEngine] = []
        self.workers: list[FakeWorker] = []
        self.catalog_calls = 0
        self.saved_calls = 0
        self._saved_stub = saved if saved is not None else (lambda voices_dir: [])
        # Streaming seam: each controller gets its own real StreamPlayback-
        # Controller backed by a shared FakeSink (plus a failing variant).
        self.sink = FakeSink()
        self.failing_sink_factory: FailingSinkFactory | None = None

        def engine_factory(**kwargs: Any) -> FakeEngine:
            engine = FakeEngine(**kwargs)
            self.engines.append(engine)
            return engine

        def worker_factory(engine: Any) -> FakeWorker:
            worker = FakeWorker(engine)
            self.workers.append(worker)
            return worker

        def catalog_fn() -> list[dict[str, str]]:
            self.catalog_calls += 1
            return catalog if catalog is not None else fake_catalog()

        def saved_fn(voices_dir: Any) -> list[str]:
            self.saved_calls += 1
            return self._saved_stub(voices_dir)

        controller_kwargs: dict[str, Any] = {}

        def stream_playback_factory():
            if self.failing_sink_factory is not None:
                factory = self.failing_sink_factory
                return StreamPlaybackController(sink_factory=factory)
            return make_stream_playback(self.sink)

        controller_kwargs["stream_playback_factory"] = stream_playback_factory

        self.engine_factory = engine_factory
        self.controller = AppController(
            data_dir=tmp_path,
            engine_factory=engine_factory,
            worker_factory=worker_factory,
            catalog=catalog_fn,
            saved_names=saved_fn,
            performance_recorder=performance_recorder,
            # Import/export complete inline (the real thread-pool path is
            # covered by TestBgOpsAsync below).
            bg_runner=run_sync,
            # Offscreen/headless test hosts (e.g. Windows CI runners without audio
            # devices) need an available device assumed so playback logic executes.
            audio_probe=lambda: True,
            **controller_kwargs,
        )
        # Pin live mode: the suite's live-path tests predate the silent
        # default; per-test opt-out covers the OFF branch explicitly.
        self.controller.livePreview = True

    @property
    def worker(self) -> FakeWorker:
        return self.workers[-1]

    @property
    def stream_player(self) -> StreamPlaybackController:
        player = self.controller._stream_playback
        assert isinstance(player, StreamPlaybackController)
        return player


@pytest.fixture()
def harness(qcoreapp, tmp_path: Path) -> Harness:
    return Harness(tmp_path)


class TestConstruction:
    def test_construction_creates_no_worker_or_engine(self, harness: Harness) -> None:
        # NFR-3.1: startup stays model-free.
        assert harness.engines == []
        assert harness.workers == []


class TestUpdateCheck:
    """GitHub Releases check: silent startup, manual refresh, sticky flag."""

    @staticmethod
    def _newer(version: str, platform_key: str | None = None):
        from vienetts_app.core.updates import ReleaseAsset, UpdateInfo

        return UpdateInfo(
            available=True,
            current_version=version,
            latest_version="v0.2.0",
            release_url="https://example.com/releases/v0.2.0",
            platform_asset=ReleaseAsset(
                name="VieNeuTTS-0.2.0-linux-x64.zip", url="https://example.com/lin"
            ),
            other_assets=(
                ReleaseAsset(name="VieNeuTTS-0.2.0-windows-x64.zip", url="https://example.com/win"),
            ),
        )

    def test_startup_check_is_silent_and_flips_sticky_flag(self, qcoreapp, tmp_path) -> None:
        seen: dict[str, object] = {}

        def checker(version: str, platform_key: str | None = None):
            seen["version"] = version
            seen["platform"] = platform_key
            return self._newer(version, platform_key)

        controller = AppController(
            data_dir=tmp_path,
            engine_factory=lambda **kw: FakeEngine(**kw),
            worker_factory=lambda engine: FakeWorker(engine),
            catalog=lambda: [],
            saved_names=lambda vd: [],
            bg_runner=run_sync,
            update_checker=checker,
            app_version="0.1.5",
            update_platform_key="linux-x64",
            audio_probe=lambda: True,
        )
        assert controller.updateAvailable is False
        assert controller.updateChecking is False
        controller.checkForUpdatesStartup()
        assert seen == {"version": "0.1.5", "platform": "linux-x64"}
        assert controller.updateAvailable is True
        assert controller.updateChecking is False
        assert controller.updateLatestVersion == "v0.2.0"
        assert controller.updateAssetName == "VieNeuTTS-0.2.0-linux-x64.zip"
        assert controller.updateAssetUrl == "https://example.com/lin"
        assert controller.updateOtherAssets == [
            {
                "name": "VieNeuTTS-0.2.0-windows-x64.zip",
                "url": "https://example.com/win",
                "size": -1,
            }
        ]
        assert controller.updatePlatformLabel == "Linux"
        assert controller.errorText == ""  # silent: no banner, no error text

    def test_manual_failure_and_crash_surface_and_reset_busy(self, qcoreapp, tmp_path) -> None:
        from vienetts_app.core.updates import UpdateInfo

        def failing(version: str, platform_key: str | None = None):
            return UpdateInfo(available=False, current_version=version, error="dns down")

        controller = AppController(
            data_dir=tmp_path,
            engine_factory=lambda **kw: FakeEngine(**kw),
            worker_factory=lambda engine: FakeWorker(engine),
            catalog=lambda: [],
            saved_names=lambda vd: [],
            bg_runner=run_sync,
            update_checker=failing,
            app_version="0.1.5",
            update_platform_key="linux-x64",
            audio_probe=lambda: True,
        )
        controller.checkForUpdates()
        assert controller.updateAvailable is False
        assert controller.updateError == "dns down"
        assert "dns down" in controller.errorText

        # A raising checker must not stick updateChecking True (stuck busy).
        def exploding(version: str, platform_key: str | None = None):
            raise RuntimeError("socket dead")

        controller = AppController(
            data_dir=tmp_path,
            engine_factory=lambda **kw: FakeEngine(**kw),
            worker_factory=lambda engine: FakeWorker(engine),
            catalog=lambda: [],
            saved_names=lambda vd: [],
            bg_runner=run_sync,
            update_checker=exploding,
            app_version="0.1.5",
            update_platform_key="linux-x64",
            audio_probe=lambda: True,
        )
        controller.checkForUpdates()
        assert controller.updateChecking is False
        assert "socket dead" in controller.errorText
        # Silent startup path resets too, without any banner.
        controller.checkForUpdatesStartup()
        assert controller.updateChecking is False

    def test_construction_never_touches_network(self, qcoreapp, tmp_path) -> None:
        def exploding(version: str, platform_key: str | None = None):
            raise AssertionError("must not check at construction")

        controller = AppController(
            data_dir=tmp_path,
            engine_factory=lambda **kw: FakeEngine(**kw),
            worker_factory=lambda engine: FakeWorker(engine),
            catalog=lambda: [],
            saved_names=lambda vd: [],
            update_checker=exploding,
            audio_probe=lambda: True,
        )
        assert controller.updateAvailable is False
        assert controller.appVersion  # build stamp or package fallback


class TestTorchAvailability:
    """Backend truthfulness: the UI must know whether this install can run
    the PyTorch/CUDA engine at all (CPU-only packaged builds cannot)."""

    @staticmethod
    def _controller(tmp_path: Path, probe) -> Any:
        return AppController(
            data_dir=tmp_path,
            engine_factory=lambda **kw: FakeEngine(**kw),
            worker_factory=lambda engine: FakeWorker(engine),
            catalog=lambda: [],
            saved_names=lambda vd: [],
            torch_probe=probe,
        )

    @pytest.mark.parametrize(
        ("probe_kwargs", "expected"),
        [
            ({"installed": True, "cuda_available": True, "cuda_version": "12.8"}, True),
            ({"installed": False}, False),
            ({"installed": True, "cuda_available": False}, False),
        ],
        ids=["usable-cuda", "torch-missing", "cuda-broken"],
    )
    def test_torch_availability_reflects_probe(
        self, qcoreapp, tmp_path: Path, probe_kwargs: dict, expected: bool
    ) -> None:
        from vienetts_app.core.detector import TorchProbe

        controller = self._controller(tmp_path, lambda: TorchProbe(**probe_kwargs))
        assert controller.torchAvailable is expected

    def test_lazy_never_probed_at_construction(self, qcoreapp, tmp_path: Path) -> None:
        calls = []

        def probe():
            calls.append(1)
            from vienetts_app.core.detector import TorchProbe

            return TorchProbe(installed=False)

        self._controller(tmp_path, probe)
        assert calls == []  # NFR-2.1: construction stays probe-free


class TestVoiceCatalog:
    def test_default_catalog_grouping_labels_entries_and_rebuild(self, harness: Harness) -> None:
        voices = harness.controller.voices
        labels = [g["label"] for g in voices]
        # Fixed order: Bắc, Trung, Nam, Khác(fallback), then cloned.
        assert labels == ["Bắc", "Trung", "Nam", "Khác"]
        bac = voices[0]["voices"]
        assert bac[0]["id"] == "Minh Đức"
        assert "Minh Đức" in bac[0]["label"]
        assert "tin tức" in bac[0]["label"]
        # Unparseable descriptions land in the fallback group.
        khac = harness.controller.voices[-1]["voices"]
        assert [v["id"] for v in khac] == ["Weird"]

        # refreshVoices rebuilds the catalog AND republishes the active
        # profile's profileVoices/profileClones (the shared picker's groups
        # and the Cloning tab's list would otherwise keep the pre-enrollment
        # state).
        before = harness.catalog_calls
        seen: list[str] = []
        harness.controller.profileCatalogChanged.connect(lambda: seen.append("catalog"))
        harness.controller.refreshVoices()
        assert harness.catalog_calls == before + 1
        assert seen == ["catalog"]

    def test_cloned_group_appended_and_alone_for_empty_catalog(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        h = Harness(tmp_path, saved=lambda vd: ["MyClone", "Other"])
        voices = h.controller.voices
        cloned = voices[-1]
        assert cloned["label"] == "Đã sao chép"
        assert [v["id"] for v in cloned["voices"]] == ["MyClone", "Other"]

        h = Harness(tmp_path, catalog=[], saved=lambda vd: ["Solo"])
        voices = h.controller.voices
        assert [g["label"] for g in voices] == ["Đã sao chép"]
        assert voices[0]["voices"][0]["id"] == "Solo"

    def test_recent_voices_mru_dedup_cap_success_only_and_persisted(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        # FR-3.4: up to 3 voices, newest first, de-duplicated, recorded when a
        # Create-tab submission is ADMITTED (its later outcome is irrelevant).
        clones = ["MyClone"]
        h = Harness(tmp_path, saved=lambda vd: list(clones))
        controller = h.controller
        assert controller.recentVoices == []
        fired: list[bool] = []
        controller.recentVoicesChanged.connect(lambda: fired.append(True))

        def submit(voice: str, stream: bool = False) -> None:
            (controller.generateStream if stream else controller.generate)("xin chào", voice)
            h.worker.fail_last(CANCELLED_MESSAGE)  # release busy for the next one

        submit("Minh Đức")
        assert [row["id"] for row in controller.recentVoices] == ["Minh Đức"]
        assert fired == [True]
        # Row shape: the persona a voice card shows, parsed from the catalog.
        assert controller.recentVoices[0] == {
            "id": "Minh Đức",
            "label": "Minh Đức — Nam · Bắc · Phong cách tin tức",
            "name": "Minh Đức",
            "gender": "Nam",
            "region": "Bắc",
            "style": "tin tức",
            "cloned": False,
        }
        submit("Hà Vy", stream=True)  # the streaming entry point counts too
        submit("MyClone")
        assert [row["id"] for row in controller.recentVoices] == ["MyClone", "Hà Vy", "Minh Đức"]
        assert controller.recentVoices[0]["cloned"] is True
        assert controller.recentVoices[0]["name"] == "MyClone"
        # Re-using a voice moves it to the front; a 4th distinct voice evicts
        # the oldest; re-using the front voice changes (and emits) nothing.
        submit("Hà Vy")
        assert [row["id"] for row in controller.recentVoices] == ["Hà Vy", "MyClone", "Minh Đức"]
        submit("Thái Sơn")
        assert [row["id"] for row in controller.recentVoices] == ["Thái Sơn", "Hà Vy", "MyClone"]
        emitted = len(fired)
        submit("Thái Sơn")
        assert len(fired) == emitted

        # Rejected submissions never touch the list: blank text, oversize
        # text, the blank (SDK default) voice, and a worker that refuses
        # admission (the app is closing).
        before = controller.recentVoices
        controller.generate("   ", "Minh Đức")
        controller.generate("a" * (GENERATE_CHAR_LIMIT + 1), "Minh Đức")
        submit("")
        h.worker.submit = lambda job: False  # type: ignore[method-assign]
        controller.generate("xin chào", "Minh Đức")
        assert controller.busy is False
        assert controller.recentVoices == before
        assert len(fired) == emitted

        # Persisted per profile and loaded by a fresh controller on the same
        # data dir — written load-modify-save, so a value another writer
        # stored meanwhile (the shell bridge's theme) is kept.
        saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert saved["recent_voices"] == {"vieneu": ["Thái Sơn", "Hà Vy", "MyClone"]}
        saved["theme"] = "dark"
        (tmp_path / "settings.json").write_text(json.dumps(saved), encoding="utf-8")
        h.worker.submit = lambda job: True  # type: ignore[method-assign]
        submit("Minh Đức")
        saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert saved["theme"] == "dark"
        rebuilt = Harness(tmp_path, saved=lambda vd: list(clones)).controller
        assert [row["id"] for row in rebuilt.recentVoices] == ["Minh Đức", "Thái Sơn", "Hà Vy"]

        # A voice the catalog no longer has is filtered on read (stored ids
        # are kept), and the catalog refresh re-emits NOTIFY.
        submit("MyClone")
        clones.clear()
        emitted = len(fired)
        controller.refreshVoices()
        assert len(fired) == emitted + 1
        assert [row["id"] for row in controller.recentVoices] == ["Minh Đức", "Thái Sơn"]
        assert controller._settings.recent_voices["vieneu"][0] == "MyClone"


class TestGenerate:
    def test_generate_char_limit_guard_and_boundary(self, harness: Harness) -> None:
        # Blank text is ignored outright.
        harness.controller.generate("   ", "Adam")
        assert harness.workers == []
        assert harness.controller.busy is False

        # OOM guard: the worker retains the finished audio in RAM, so a
        # document-scale paste must be refused before any job starts — for
        # both entry points.
        oversize = "a" * (GENERATE_CHAR_LIMIT + 1)
        harness.controller.generate(oversize, "Adam")
        assert harness.workers == []
        assert harness.controller.busy is False
        assert "quá dài" in harness.controller.errorText
        assert f"{GENERATE_CHAR_LIMIT:,}" in harness.controller.errorText
        harness.controller.generateStream(oversize, "Adam")
        assert harness.workers == []
        assert harness.controller.busy is False
        assert harness.controller.streamActive is False

        # Text exactly at the limit is accepted.
        harness.controller.generate("a" * GENERATE_CHAR_LIMIT, "Adam")
        (request,) = harness.worker.submitted
        assert request.request.mode == "stream"

        # Settings feed the submitted request; a blank voice maps to the SDK
        # default.
        harness.controller.temperature = 0.9
        harness.controller.generate("hi", "")
        request = harness.worker.submitted[-1]
        assert request.request.temperature == pytest.approx(0.9)
        assert request.request.voice is None  # blank voice → SDK default

    def test_prewarm_creates_worker_and_submits_silent_warmup(self, harness: Harness) -> None:
        harness.controller.prewarm_engine()
        assert len(harness.workers) == 1  # lazily created, engine NOT loaded
        (op,) = harness.worker.submitted
        assert isinstance(op, WarmupOp)
        assert harness.controller.busy is False  # prewarm never blocks the UI
        assert harness.controller.errorText == ""

        # Already-initialized engine → no second warmup op.
        harness.engines[0].is_initialized = True
        harness.controller.prewarm_engine()
        assert len(harness.worker.submitted) == 1

    def test_progress_updates_fraction_state_and_never_clobbers_cancel(
        self, harness: Harness
    ) -> None:
        harness.controller.generate("hi", "")
        assert harness.controller.foregroundJobState == "queued"
        harness.worker.progress_last(1, 4)
        assert harness.controller.foregroundJobState == "generating"
        harness.worker.progress_last(0, 1, "synthesizing")
        assert harness.controller.progress == pytest.approx(0.0)
        harness.worker.progress_last(1, 1, "synthesizing")
        assert harness.controller.progress == pytest.approx(1.0)

        harness.controller.cancel()
        assert harness.controller.foregroundJobState == "cancel_requested"
        # Emitted before the cancel, delivered after: must not revive.
        harness.worker.progress_last(1, 4)
        assert harness.controller.foregroundJobState == "cancel_requested"

    def test_error_cancel_terminal_paths_and_cancel_guards(self, harness: Harness) -> None:
        # Error path surfaces the message and clears busy.
        harness.controller.generate("hi", "")
        harness.worker.fail_last("Voice 'X' not found")
        assert harness.controller.errorText == "Voice 'X' not found"
        assert harness.controller.busy is False

        # Cancel path resets busy silently and notifies via cancelled().
        fired: list[bool] = []
        harness.controller.cancelled.connect(lambda: fired.append(True))
        harness.controller.generate("hi", "")
        harness.worker.fail_last("Cancelled by user")
        assert harness.controller.busy is False
        assert harness.controller.errorText == ""  # not a scary error
        assert fired == [True]  # transient notification instead

        # Cancel without a foreground job id just clears the busy flag.
        harness.controller._busy = True
        harness.controller.cancel()
        assert harness.controller.busy is False

        harness.controller.generate("hi", "")
        job = harness.worker.submitted[-1]
        harness.controller.cancel()
        assert harness.worker.cancelled_job_ids == [job.id]

        # No worker: cancel still resets busy and marks the job cancelled.
        harness.controller.generate("hi", "")
        harness.controller._worker = None
        harness.controller.cancel()
        assert harness.controller.busy is False
        assert harness.controller.foregroundJobState == "cancelled"


class TestExport:
    def test_completed_artifact_enables_copy_export_without_held_numpy_audio(
        self, harness: Harness, tmp_path: Path
    ) -> None:
        source = write_wav_file(np.full(480, 0.25, dtype=np.float32), tmp_path / "job.wav")
        artifact = SynthesisArtifact(
            job_id="0" * 32,
            path=source,
            sample_rate=48_000,
            samples=480,
            duration_ms=10,
        )
        harness.controller.generate("hi", "")
        job = harness.worker.submitted[-1]
        artifact = SynthesisArtifact(
            job_id=job.id,
            path=artifact.path,
            sample_rate=artifact.sample_rate,
            samples=artifact.samples,
            duration_ms=artifact.duration_ms,
        )
        harness.worker.complete_last(artifact)

        target = tmp_path / "export.wav"
        assert harness.controller.hasArtifact is True
        assert harness.controller.hasAudio is True
        assert not hasattr(harness.controller, "_audio")
        assert harness.controller.exportWav(str(target))
        assert target.is_file()
        info = sf.info(str(target))
        assert info.subtype == "PCM_16"
        data, sr = read_wav(target)
        assert sr == 48_000
        src_data, _ = read_wav(source)
        assert np.allclose(data, src_data, atol=1e-3)

    def test_failed_copy_preserves_managed_artifact(
        self, harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vienetts_app.core import audio

        harness.controller.generate("hi", "")
        job = harness.worker.submitted[-1]
        artifact = make_artifact(tmp_path / "job.wav", job.id)
        harness.worker.complete_last(artifact)

        def fail_export(*_args, **_kwargs):
            raise OSError("full")

        monkeypatch.setattr(audio, "export_wav_file", fail_export)
        assert harness.controller.exportWav(str(tmp_path / "out.wav"))
        assert artifact.path.exists()
        assert "Xuất WAV thất bại" in harness.controller.errorText

    def test_export_protects_retired_artifact_until_background_copy_releases(
        self, harness: Harness, tmp_path: Path
    ) -> None:
        queued: list[tuple[Any, Any]] = []

        def defer(work, done, _parent, *, on_error=None):
            queued.append((work, done))

        harness.controller.generate("first", "")
        first_job = harness.worker.submitted[-1]
        first = make_artifact(tmp_path / "first.wav", first_job.id)
        harness.worker.complete_last(first)
        harness.controller._run_bg = defer
        target = tmp_path / "export.wav"
        assert harness.controller.exportWav(str(target))

        harness.controller.generate("second", "")
        second_job = harness.worker.submitted[-1]
        harness.worker.complete_last(make_artifact(tmp_path / "second.wav", second_job.id))
        assert first.path.exists()

        work, done = queued.pop(0)
        done(work())
        assert target.is_file()
        assert sf.info(str(target)).subtype == "PCM_16"
        assert not first.path.exists()

    def test_export_path_forms_and_empty_path_resolution(self, qcoreapp, tmp_path: Path) -> None:
        """Destination forms (path string, file:// URL) and empty-path
        resolution (settings output_dir + timestamped name + export format)."""
        from vienetts_app.core.audio import read_wav

        out_dir = tmp_path / "exports"
        (tmp_path / "settings.json").write_text(
            json.dumps({"output_dir": str(out_dir), "export_format": "mp3"}),
            encoding="utf-8",
        )
        h = Harness(tmp_path)
        assert h.controller.exportFormat == "mp3"

        # No audio committed yet: export is a fast refusal with an error.
        empty_target = tmp_path / "x.wav"
        assert h.controller.exportWav(str(empty_target)) is False
        assert h.controller.errorText != ""
        assert not empty_target.exists()

        h.controller.generate("hi", "")
        h.worker.complete_last(
            make_artifact(tmp_path / "source.wav", h.worker.submitted[-1].id, 24_000)
        )

        # Plain path string.
        target = tmp_path / "out" / "clip.wav"
        assert h.controller.exportWav(str(target)) is True
        assert h.controller.lastExportPath == str(target)
        data, sr = read_wav(target)
        assert sr == 48_000  # synthesis audio is 48 kHz
        assert data.dtype == np.float32 and len(data) == 24_000

        # file:// URL input works too.
        url_target = tmp_path / "out" / "clip_url.wav"
        file_url = f"file://{url_target.resolve()}"
        assert h.controller.exportWav(file_url) is True
        assert Path(h.controller.lastExportPath) == url_target.resolve()
        data, sr = read_wav(url_target)
        assert sr == 48_000
        assert len(data) == 24_000

        # Empty path on exportWav → settings output_dir + timestamped wav name.
        assert h.controller.exportWav("") is True
        path = Path(h.controller.lastExportPath)
        assert path.parent == out_dir
        assert re.fullmatch(r"vienetts_\d{8}_\d{6}\.wav", path.name)
        _data, sr = read_wav(path)
        assert sr == 48_000

        # Empty path on exportAudio honors the exportFormat setting.
        assert h.controller.exportAudio("") is True
        mp3_path = Path(h.controller.lastExportPath)
        assert mp3_path.parent == out_dir
        assert re.fullmatch(r"vienetts_\d{8}_\d{6}\.mp3", mp3_path.name)
        assert sf.info(str(mp3_path)).format == "MP3"


class TestDefaultExportPath:
    def test_default_export_path_standard_and_fallback(
        self, qcoreapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            QStandardPaths,
            "writableLocation",
            staticmethod(lambda _loc: "/xdg/music"),
        )
        controller = AppController(data_dir=tmp_path, bg_runner=run_sync)
        path = controller._default_export_path()
        assert path.parent == Path("/xdg/music/VieNeuTTS")
        assert re.fullmatch(r"vienetts_\d{8}_\d{6}\.wav", path.name)
        # outputDirUrl reflects the default (and an explicit setting below).
        assert controller.outputDirUrl == "file:///xdg/music/VieNeuTTS"

        monkeypatch.setattr(
            QStandardPaths,
            "writableLocation",
            staticmethod(lambda _loc: ""),
        )
        path_fallback = controller._default_export_path()
        assert path_fallback.parent == Path.home() / "Music" / "VieNeuTTS"

        # Pure path→URL plumbing shares this seam.
        assert controller.pathToUrl(r"C:\Users\Alice\Music") == "file:///C:/Users/Alice/Music"
        # So does the debounced editor-chip metric seam: one call, both values.
        text = "Xin chào 你好 thế giới"
        assert controller.textMetrics(text) == {
            "words": controller.wordCount(text),
            "seconds": controller.estimateDurationSeconds(text),
        }

        controller.outputDir = "/custom/export/folder"
        assert controller.outputDirUrl == "file:///custom/export/folder"


class TestImportDocument:
    def _import_and_collect(self, h: "Harness", path: str) -> dict[str, str]:
        got: dict[str, str] = {}
        h.controller.documentImported.connect(
            lambda p, t: got.update(path=p, text=t), Qt.DirectConnection
        )
        assert h.controller.importDocument(path) is True
        return got

    def test_import_txt_returns_text_from_path_and_file_url(self, qcoreapp, tmp_path: Path) -> None:
        doc = tmp_path / "note.txt"
        doc.write_text("Xin chào\nthế giới", encoding="utf-8")
        h = Harness(tmp_path)
        got = self._import_and_collect(h, str(doc))
        assert got["text"] == "Xin chào\nthế giới"
        assert h.controller.errorText == ""
        assert h.controller.importing is False

        url_doc = tmp_path / "url_note.txt"
        url_doc.write_text("Hello via QUrl", encoding="utf-8")
        h = Harness(tmp_path)
        got = self._import_and_collect(h, f"file://{url_doc.resolve()}")
        assert got["text"] == "Hello via QUrl"
        assert h.controller.errorText == ""

        # Missing file: empty text plus an error message.
        h = Harness(tmp_path)
        got = self._import_and_collect(h, str(tmp_path / "nope.txt"))
        assert got["text"] == ""
        assert h.controller.errorText != ""

        # Unsupported extension is named in the error.
        doc = tmp_path / "bad.xyz"
        doc.write_text("data", encoding="utf-8")
        h = Harness(tmp_path)
        got = self._import_and_collect(h, str(doc))
        assert got["text"] == ""
        assert ".xyz" in h.controller.errorText

        # A corrupt docx fails without crashing.
        fake = tmp_path / "fake.docx"
        fake.write_bytes(b"not a zip")
        h = Harness(tmp_path)
        got = self._import_and_collect(h, str(fake))
        assert got["text"] == ""
        assert h.controller.errorText != ""

    @pytest.mark.parametrize(
        ("keep_timestamps", "expected_text"),
        [
            (False, "Xin chào thế giới."),
            (True, "1\n00:00:00,000 --> 00:00:02,000\nXin chào thế giới.\n"),
        ],
        ids=["clean-text", "keep-timestamps"],
    )
    def test_srt_import_respects_keep_timestamps_flag(
        self, qcoreapp, tmp_path: Path, keep_timestamps: bool, expected_text: str
    ) -> None:
        raw = "1\n00:00:00,000 --> 00:00:02,000\nXin chào thế giới.\n"
        doc = tmp_path / "sub.srt"
        doc.write_text(raw, encoding="utf-8")
        h = Harness(tmp_path)
        h.controller.srtKeepTimestamps = keep_timestamps
        got = self._import_and_collect(h, str(doc))
        assert got["text"] == expected_text


class TestVoiceOps:
    def test_add_voice_passthrough_all_slot_arity_forms(self, harness: Harness) -> None:
        # Request-field passthrough for every accepted arity. Task 6.3: an
        # enrollment carries what the capability table requires — the
        # reference transcript (Qwen3-TTS Base needs it, VieNeu's SDK
        # ignores it), the consent this session recorded, and the profile
        # whose catalog the clone belongs to. Older callers (and a QML host
        # without the capability field) submit three arguments: no
        # transcript, and no consent recorded yet.
        harness.controller.addVoice("MyVoice", "/ref.wav", False)
        (job,) = harness.worker.submitted
        assert isinstance(job, SynthesisJob)
        op = job.request
        assert isinstance(op, VoiceOp)
        assert (op.op, op.name, op.clip_path, op.denoise) == ("add", "MyVoice", "/ref.wav", False)
        assert (op.transcript, op.consent) == ("", False)
        assert harness.controller.busy is True

        # 4-arg form with consent recorded + transcript + active profile.
        harness.controller.acknowledgeConsent()
        harness.controller.addVoice("Other", "/ref2.wav", True, "xin chào")
        op = harness.worker.submitted[-1].request
        assert (op.op, op.name, op.clip_path, op.denoise) == ("add", "Other", "/ref2.wav", True)
        assert (op.profile, op.transcript, op.consent) == ("vieneu", "xin chào", True)
        assert harness.controller.busy is True

        # QML resolves a slot by argument count, so the 3-argument form (older
        # hosts) and the 4-argument form (the transcript the capability table
        # requires) must BOTH be registered on the metaobject.
        mo = harness.controller.metaObject()
        signatures = {
            bytes(mo.method(i).methodSignature()).decode() for i in range(mo.methodCount())
        }
        assert "addVoice(QString,QString,bool)" in signatures
        assert "addVoice(QString,QString,bool,QString)" in signatures

    def test_add_done_refreshes_voices_and_clears_busy(self, qcoreapp, tmp_path: Path) -> None:
        saved: list[str] = []

        h = Harness(tmp_path, saved=lambda vd: list(saved))
        before = h.saved_calls
        h.controller.addVoice("Fresh", "/r.wav", True)
        saved.append("Fresh")
        h.worker.complete_last({"op": "add", "name": "Fresh"}, "cloning")
        assert h.saved_calls == before + 1  # the refresh rebuild
        cloned = h.controller.voices[-1]
        assert cloned["label"] == "Đã sao chép"
        assert [v["id"] for v in cloned["voices"]] == ["Fresh"]
        assert h.controller.busy is False

    def test_remove_voice_submits_and_refreshes(self, qcoreapp, tmp_path: Path) -> None:
        h = Harness(tmp_path, saved=lambda vd: ["Doomed"])
        h.controller.removeVoice("Doomed")
        (job,) = h.worker.submitted
        op = job.request
        assert (op.op, op.name) == ("remove", "Doomed")
        assert op.profile == "vieneu"  # removal carries the active profile
        h.worker.complete_last({"op": "remove", "name": "Doomed"}, "cloning")
        # catalog rebuilt (cloned group still last, now sourced from the stub)
        assert h.controller.voices[-1]["label"] == "Đã sao chép"

    def test_denoise_preview_written_at_native_rate(self, harness: Harness, tmp_path: Path) -> None:
        from vienetts_app.core.audio import read_wav

        playback = FakeFilePlayback()
        harness.controller.attach_file_playback(playback)
        harness.controller.denoisePreview("/clip.wav")
        assert playback.stops >= 1  # any running temp-file playback is halted first
        (job,) = harness.worker.submitted
        op = job.request
        assert (op.op, op.clip_path) == ("denoise", "/clip.wav")
        # Simulate running playback before the op completes: the completion
        # must stop it again before replacing the preview file.
        playback.stops = 0
        harness.worker.complete_last(
            {
                "op": "denoise",
                "audio": np.full(44_100, 0.25, dtype=np.float32),
                "sample_rate": 44_100,
            },
            "cloning",
        )
        assert playback.stops >= 1
        preview = Path(harness.controller.previewPath)
        assert preview.parent == tmp_path  # unique per completion, never fixed preview.wav
        assert preview.stem.startswith("preview_") and preview.suffix == ".wav"
        _data, sr = read_wav(preview)
        assert sr == 44_100  # denoise output is NOT 48 kHz

    def test_voice_op_error_surfaces(self, harness: Harness) -> None:
        harness.controller.addVoice("X", "/r.wav", True)
        harness.worker.fail_last("add failed")
        assert harness.controller.errorText == "add failed"
        assert harness.controller.busy is False

        # The voice-op failure route shares _set_error with the text route:
        # a models-missing payload re-classifies the flag here too.
        harness.controller.addVoice("X", "/r.wav", True)
        harness.worker.fail_last(MODELS_MISSING_MESSAGE)
        assert harness.controller.modelsMissing is True


class TestSettingsSeam:
    def test_valid_settings_apply_and_persist(self, harness: Harness) -> None:
        harness.controller.theme = "dark"
        harness.controller.language = "en"
        harness.controller.modelRepo = "someone/vieneu-tts-custom"
        harness.controller.temperature = 1.2
        harness.controller.speed = 1.3
        harness.controller.silenceP = 0.35
        harness.controller.defaultVoice = "Minh Đức"
        harness.controller.outputDir = "/tmp/xyz"

        notifications = []
        harness.controller.aiSettingsChanged.connect(lambda: notifications.append(1))
        ai_fields = {
            "asrApiBaseUrl": ("asr_api_base_url", "https://asr.example/v1"),
            "asrApiKey": ("asr_api_key", "whisper-key"),
            "asrApiModel": ("asr_api_model", "whisper-custom"),
            "asrCloudFallback": ("asr_cloud_fallback", True),
            "diarizationDevice": ("diarization_device", "cuda"),
            "llmModelRefine": ("llm_model_refine", "refine"),
            "llmModelTranslate": ("llm_model_translate", "translate"),
            "llmModelFit": ("llm_model_fit", "fit"),
            "llmConcurrency": ("llm_concurrency", 3),
            "llmTimeoutS": ("llm_timeout_s", 180),
            "llmBatchSize": ("llm_batch_size", 30),
        }
        for name, (_, value) in ai_fields.items():
            setattr(harness.controller, name, value)
        assert len(notifications) == len(ai_fields)
        harness.controller.llmConcurrency = True
        assert harness.controller.llmConcurrency == 3 and len(notifications) == len(ai_fields)
        harness.controller.asrCloudFallback = 0  # bool flag: an int is refused
        assert harness.controller.asrCloudFallback is True
        assert len(notifications) == len(ai_fields)
        data = json.loads((harness.tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert all(data[key] == value for key, value in ai_fields.values())
        assert data["theme"] == "dark"
        assert data["language"] == "en"
        assert data["model_repo"] == "someone/vieneu-tts-custom"
        assert data["temperature"] == pytest.approx(1.2)
        assert data["speed"] == pytest.approx(1.3)
        assert data["silence_p"] == pytest.approx(0.35)
        assert data["default_voice"] == "Minh Đức"

        # Persistence, not just the in-memory round-trip: a FRESH controller
        # over the same data_dir reads the applied values back from disk.
        reloaded = AppController(data_dir=harness.tmp_path, bg_runner=run_sync)
        assert all(getattr(reloaded, name) == value for name, (_, value) in ai_fields.items())
        assert reloaded.theme == "dark"
        assert reloaded.language == "en"
        assert reloaded.modelRepo == "someone/vieneu-tts-custom"
        assert reloaded.temperature == pytest.approx(1.2)
        assert reloaded.speed == pytest.approx(1.3)
        assert reloaded.silenceP == pytest.approx(0.35)
        assert reloaded.defaultVoice == "Minh Đức"
        assert reloaded.outputDir == "/tmp/xyz"

        # A blank model_repo write resets back to the official default and
        # persists the reset.
        harness.controller.modelRepo = "   "
        assert harness.controller.modelRepo == ""
        data = json.loads((harness.tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert data["model_repo"] == ""

    def test_invalid_settings_ignored_with_error(self, harness: Harness) -> None:
        harness.controller.backend = "gpu"
        assert harness.controller.backend == "auto"
        assert "backend" in harness.controller.errorText

        harness.controller.temperature = 99.0
        assert harness.controller.temperature == pytest.approx(0.4)
        assert "temperature" in harness.controller.errorText

        harness.controller.language = "fr"
        assert harness.controller.language == "system"
        assert "language" in harness.controller.errorText

        harness.controller.modelRepo = "no-slash"
        assert harness.controller.modelRepo == ""
        assert "model_repo" in harness.controller.errorText

        harness.controller.speed = 3.5
        assert harness.controller.speed == pytest.approx(1.0)
        assert "speed" in harness.controller.errorText

        harness.controller.silenceP = -0.5
        assert harness.controller.silenceP == pytest.approx(0.15)
        assert "silence_p" in harness.controller.errorText

    def test_applied_language_pinned_at_construction(self, qcoreapp, tmp_path: Path) -> None:
        (tmp_path / "settings.json").write_text(json.dumps({"language": "en"}), encoding="utf-8")
        harness = Harness(tmp_path)
        assert harness.controller.appliedLanguage == "en"
        harness.controller.language = "vi"
        assert harness.controller.appliedLanguage == "en"

    def test_m4b_bitrate_setting_persists_emits_and_rejects_invalid(self, harness: Harness) -> None:
        assert harness.controller.m4bBitrate == "96k"
        emitted: list[str] = []
        harness.controller.m4bBitrateChanged.connect(
            lambda: emitted.append(harness.controller.m4bBitrate)
        )

        # Property setter persists, emits, and clears errorText.
        harness.controller.m4bBitrate = "128k"
        assert harness.controller.m4bBitrate == "128k"
        assert harness.controller.errorText == ""
        assert emitted == ["128k"]
        data = json.loads((harness.tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert data["m4b_bitrate"] == "128k"

        # Writing the same value is a no-op (no duplicate signal).
        harness.controller.m4bBitrate = "128k"
        assert emitted == ["128k"]

        # QML slot setter updates, persists, and survives controller reload.
        harness.controller.setM4bBitrate("64k")
        assert harness.controller.m4bBitrate == "64k"
        assert emitted == ["128k", "64k"]
        data = json.loads((harness.tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert data["m4b_bitrate"] == "64k"
        reloaded = AppController(data_dir=harness.tmp_path, bg_runner=run_sync)
        try:
            assert reloaded.m4bBitrate == "64k"
        finally:
            reloaded.shutdown()

        # Invalid values (unknown string or non-string) do not mutate or emit
        # and surface feedback on errorText.
        harness.controller.m4bBitrate = "320k"
        assert harness.controller.m4bBitrate == "64k"
        assert emitted == ["128k", "64k"]
        assert "m4b_bitrate" in harness.controller.errorText

        harness.controller.m4bBitrate = 96  # type: ignore[assignment]
        assert harness.controller.m4bBitrate == "64k"
        assert emitted == ["128k", "64k"]
        assert "m4bBitrate" in harness.controller.errorText


class TestNeedsRestart:
    """Engine-affecting writes never diverge from the serving engine.

    While work owns the worker the write is refused; while the engine is
    idle it is retired on the spot, so the next submission rebuilds under
    the new values — a job's stamped context always names what actually
    rendered it.
    """

    def test_settings_changes_apply_freely_before_the_engine_exists(self, harness: Harness) -> None:
        # Before the engine exists, backend changes are applied freely.
        harness.controller.backend = "onnx"
        assert harness.controller.backend == "onnx"

        # Invalid values are rejected without touching anything — not even
        # with an engine already built.
        harness.controller.generate("hi", "")
        harness.controller.backend = "quantum"
        assert harness.controller.backend == "onnx"
        assert harness.engines[0].closed is False

    def test_change_after_init_retires_the_idle_engine(self, harness: Harness) -> None:
        # One node loops the three engine-affecting attrs (was parametrized).
        for attr, val in (
            ("backend", "torch"),
            ("precision", "fp32"),
            ("modelRepo", "someone/vieneu-tts-custom"),
        ):
            harness.controller.generate("hi", "")
            harness.worker.complete_last(
                make_artifact(harness.tmp_path / "done.wav", harness.worker.submitted[-1].id)
            )
            assert harness.controller.busy is False
            engine = harness.engines[-1]
            assert engine.closed is False

            setattr(harness.controller, attr, val)
            assert getattr(harness.controller, attr) == val
            assert engine.closed is True

        # A retired engine rebuilds with the new value on the next submission.
        harness.controller.generate("again", "")
        assert harness.engines[-1].init_kwargs["model_repo"] == "someone/vieneu-tts-custom"

    def test_change_refused_while_work_owns_the_engine(self, harness: Harness) -> None:
        # One node loops the three engine-affecting attrs (was parametrized).
        for attr, val in (
            ("backend", "torch"),
            ("precision", "fp32"),
            ("modelRepo", "someone/vieneu-tts-custom"),
        ):
            harness.controller.generate("hi", "")
            old = getattr(harness.controller, attr)
            setattr(harness.controller, attr, val)
            assert getattr(harness.controller, attr) == old
            assert "khi đang xử lý" in harness.controller.errorText
            assert harness.engines[-1].closed is False
            harness.worker.complete_last(
                make_artifact(harness.tmp_path / "done.wav", harness.worker.submitted[-1].id)
            )

    def test_engine_uses_current_settings(self, qcoreapp, tmp_path: Path) -> None:
        h = Harness(tmp_path)
        h.controller.backend = "onnx"
        h.controller.precision = "fp32"
        h.controller.modelRepo = "someone/vieneu-tts-custom"
        h.controller.generate("hi", "")
        kwargs = h.engines[0].init_kwargs
        assert kwargs["backend"] == "onnx"
        assert kwargs["precision"] == "fp32"
        assert Path(kwargs["voices_dir"]) == tmp_path / "voices"
        assert kwargs["model_repo"] == "someone/vieneu-tts-custom"

    def test_ort_knobs_reach_the_engine_only_when_set(self, qcoreapp, tmp_path: Path) -> None:
        # perf track 7.1: defaults leave the factory call exactly as before.
        from vienetts_app.core.engine import OrtTuning
        from vienetts_app.core.models import Settings
        from vienetts_app.core.settings import save_settings

        h = Harness(tmp_path / "default")
        h.controller.generate("hi", "")
        assert "threads" not in h.engines[0].init_kwargs
        assert "ort_tuning" not in h.engines[0].init_kwargs

        tuned_dir = tmp_path / "tuned"
        save_settings(
            Settings(
                ort_intra_op_threads=4,
                ort_step_single_thread=True,
                ort_spin_during_job=True,
                blas_threads=2,
            ),
            data_dir=tuned_dir,
        )
        h = Harness(tuned_dir)
        h.controller.generate("hi", "")
        kwargs = h.engines[0].init_kwargs
        assert kwargs["threads"] == 4
        # The BLAS cap is process-wide and applied in __main__ before numpy
        # loads; the engine never sees it (so the 7.4 default changes nothing here).
        assert kwargs["ort_tuning"] == OrtTuning(
            step_session_single_thread=True, spin_during_job=True
        )


class TestConsent:
    def test_consent_persistence_and_corrupt_fallback(self, qcoreapp, tmp_path: Path) -> None:
        h = Harness(tmp_path)
        assert h.controller.consentGiven is False
        h.controller.acknowledgeConsent()
        assert h.controller.consentGiven is True
        data = json.loads((tmp_path / "cloning_consent.json").read_text(encoding="utf-8"))
        assert data == {"consent": True}
        h2 = Harness(tmp_path)
        assert h2.controller.consentGiven is True

        (tmp_path / "cloning_consent.json").write_text("not json", encoding="utf-8")
        h3 = Harness(tmp_path)
        assert h3.controller.consentGiven is False


class TestLifecycle:
    def test_shutdown_stops_worker_and_is_safe_without_one(self, harness: Harness) -> None:
        harness.controller.generate("hi", "")
        harness.controller.shutdown()
        assert harness.worker.stopped is True
        assert harness.engines[0].closed is True

        # A second shutdown with no worker left must not raise.
        harness.controller.shutdown()
        assert harness.controller.busy is False

        # Next engine still builds after a shutdown.
        harness.controller.generate("again", "")
        assert len(harness.engines) == 2

    def test_shutdown_defers_engine_close_while_worker_thread_alive(self, harness: Harness) -> None:
        # Regression: a worker stuck inside a non-cancellable SDK call used to
        # get its engine closed (and the running QThread dropped) — a native
        # crash at quit. The pair must be RETIRED instead, and a later
        # shutdown() finishes the teardown once the thread has exited.
        harness.controller.generate("hi", "")
        harness.worker.isRunning = lambda: True  # type: ignore[method-assign]
        harness.controller.shutdown()
        assert harness.worker.stopped is True
        assert harness.engines[0].closed is False  # deferred, not closed
        assert harness.controller._retired_workers == [(harness.worker, harness.engines[0])]

        harness.worker.isRunning = lambda: False  # type: ignore[method-assign]
        harness.controller.shutdown()  # retry path closes it
        assert harness.engines[0].closed is True
        assert harness.controller._retired_workers == []

    def test_setting_persist_failure_surfaces_error_not_traceback(
        self, harness: Harness, monkeypatch
    ) -> None:
        # Regression: _set_setting caught only ValueError; a disk-full/
        # read-only OSError raised straight through the Qt slot.
        import vienetts_app.ui.controller as controller_module

        def boom(_settings, _data_dir):
            raise OSError("disk full")

        monkeypatch.setattr(controller_module, "save_settings", boom)
        previous_theme = harness.controller.theme
        harness.controller.theme = "dark"  # must not raise
        assert "Could not save settings" in harness.controller.errorText
        assert "disk full" in harness.controller.errorText
        assert harness.controller.theme == previous_theme  # rolled back atomically


class TestStreaming:
    """Streaming lifecycle contracts, with PCM retained only in the transport."""

    def test_generate_stream_submits_stream_request_fields(self, harness: Harness) -> None:
        # generate() is the same code path (_submit_text_job), covered here so
        # the batch entry point keeps end-to-end coverage.
        harness.controller.generate("Xin chào", "Minh Đức")
        assert len(harness.workers) == 1  # lazily created
        assert harness.worker.started is True
        (request,) = harness.worker.submitted
        assert isinstance(request.request, TTSRequest)
        assert request.request.mode == "stream"
        assert request.request.text == "Xin chào"
        assert request.request.voice == "Minh Đức"
        assert harness.controller.busy is True

        harness.controller.generateStream("Xin chào", "Minh Đức")
        request = harness.worker.submitted[-1]
        assert isinstance(request.request, TTSRequest)
        assert request.request.mode == "stream"
        assert request.request.text == "Xin chào"
        assert request.request.voice == "Minh Đức"
        assert harness.controller.busy is True
        assert harness.controller.streamActive is True

        # Settings feed the submitted request.
        harness.controller.temperature = 0.9
        harness.controller.speed = 1.2
        harness.controller.silenceP = 0.25
        harness.controller.generateStream("hi", "")
        request = harness.worker.submitted[-1]
        assert request.request.mode == "stream"
        assert request.request.temperature == pytest.approx(0.9)
        assert request.request.speed == pytest.approx(1.2)
        assert request.request.silence_p == pytest.approx(0.25)

        # Blank text is a no-op: nothing is submitted.
        harness.controller.generateStream("   ", "Adam")
        assert len(harness.worker.submitted) == 3

    def test_generate_stream_trace_content_safe_and_marks_boundaries(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        recorder = PerformanceRecorder(enabled=True)
        harness = Harness(tmp_path, performance_recorder=recorder)
        harness.controller.generateStream("private words", "Minh Đức")

        (request,) = harness.worker.submitted
        (trace,) = recorder.snapshot(request.id)
        assert trace["tags"] == {"char_count": 13, "mode": "stream", "streaming": True}
        serialized = json.dumps(trace, ensure_ascii=False)
        assert "private words" not in serialized
        assert "Minh Đức" not in serialized

        # Controller boundaries and completion are recorded in order.
        harness.worker.chunk_ready.emit(JobChunk(request.id, sample_count=4, peak=0.0))
        harness.worker.complete_last(make_artifact(tmp_path / "trace.wav", request.id, 4))

        (trace,) = recorder.snapshot(request.id)
        names = [event["name"] for event in trace["events"]]
        assert names.index("submitted") < names.index("controller_first_chunk")
        assert names.index("controller_first_chunk") < names.index("controller_done")
        assert trace["outcome"] == "completed"

        # Cancel and error finish the trace with distinct outcomes.
        harness.controller.generateStream("cancel me", "")
        cancel_job = harness.worker.submitted[-1]
        harness.controller.cancel()
        harness.worker.fail_last(CANCELLED_MESSAGE)
        (cancel_trace,) = recorder.snapshot(cancel_job.id)
        assert "cancel_requested" in [event["name"] for event in cancel_trace["events"]]
        assert cancel_trace["outcome"] == "cancelled"

        harness.controller.generate("fail me", "")
        fail_job = harness.worker.submitted[-1]
        harness.worker.fail_last("engine failed")
        (fail_trace,) = recorder.snapshot(fail_job.id)
        assert [event["name"] for event in fail_trace["events"]] == [
            "submitted",
            "controller_error",
        ]
        assert fail_trace["outcome"] == "failed"

    def test_done_retains_audio_resets_active_export_works(
        self, harness: Harness, tmp_path: Path
    ) -> None:
        harness.controller.generateStream("hi", "")
        job = harness.worker.submitted[-1]
        transport = job.live_transport
        assert transport is not None
        transport.put(memoryview(bytes(28_800)))
        harness.controller._stream_playback.notify_transport_available()
        harness.worker.complete_last(make_artifact(tmp_path / "stream.wav", job.id, 48_000))
        assert harness.controller.hasArtifact is True
        assert harness.controller.busy is False
        assert harness.controller.streamActive is True
        assert harness.controller.exportWav(str(tmp_path / "export.wav")) is True
        assert (tmp_path / "export.wav").is_file()
        assert wait_until(lambda: harness.controller.streamActive is False, timeout=3.0)

        # An empty transport flips streamActive immediately on done — no
        # drain window is armed.
        harness.controller.generateStream("hi", "")
        job = harness.worker.submitted[-1]
        harness.worker.complete_last(make_artifact(tmp_path / "empty.wav", job.id, 8))
        assert harness.controller.streamActive is False

    def test_live_preview_off_on_and_persist(self, harness: Harness, tmp_path: Path) -> None:
        from vienetts_app.core.settings import load_settings

        # Off: silent submit + auto-replay from file.
        assert harness.controller.livePreview is True  # harness pins live
        harness.controller.livePreview = False
        assert load_settings(harness.tmp_path).live_preview is False
        playback = FakeFilePlayback()
        harness.controller.attach_file_playback(playback)
        harness.controller.generateStream("hi", "")
        job = harness.worker.submitted[-1]
        assert job.live_transport is None
        assert harness.controller.streamActive is False
        artifact = make_artifact(tmp_path / "silent.wav", job.id, 48_000)
        harness.worker.complete_last(artifact)
        assert harness.controller.hasArtifact is True
        assert playback.played == [str(artifact.path)]
        assert harness.controller.replayActive is True

        # On: live session retained, no auto-replay.
        harness.controller.livePreview = True
        playback = FakeFilePlayback()
        harness.controller.attach_file_playback(playback)
        harness.controller.generateStream("hi", "")
        job = harness.worker.submitted[-1]
        assert job.live_transport is not None
        artifact = make_artifact(tmp_path / "live.wav", job.id, 8)
        harness.worker.complete_last(artifact)
        assert playback.played == []
        assert harness.controller.replayActive is False

    def test_slot_cancel_and_error_stop_sink_immediately(self, harness: Harness) -> None:
        # Slot cancel: worker cancel + streamActive false + sink hard-stop.
        harness.controller.generateStream("hi", "")
        job = harness.worker.submitted[-1]
        transport = job.live_transport
        assert transport is not None
        transport.put(memoryview(bytes(28_800)))
        harness.controller._stream_playback.notify_transport_available()
        harness.controller.cancel()
        assert harness.worker.cancelled_job_ids == [job.id]
        assert harness.controller.streamActive is False
        assert harness.sink.calls[-1] == "stop"
        assert harness.sink.device.readData(4096) == b""

        # Cancelled message path: silent reset with cancelled() notification.
        fired: list[bool] = []
        harness.controller.cancelled.connect(lambda: fired.append(True))
        harness.controller.generateStream("hi", "")
        job = harness.worker.submitted[-1]
        harness.worker.chunk_ready.emit(JobChunk(job.id, sample_count=32, peak=1.0))
        harness.worker.fail_last(CANCELLED_MESSAGE)
        assert harness.controller.streamActive is False
        assert harness.controller.busy is False
        assert harness.controller.errorText == ""
        assert fired == [True]

        # Real error path also stops playback and surfaces the message.
        harness.controller.generateStream("hi", "")
        job = harness.worker.submitted[-1]
        transport = job.live_transport
        assert transport is not None
        transport.put(memoryview(bytes(28_800)))
        harness.controller._stream_playback.notify_transport_available()
        harness.worker.fail_last("Voice 'X' not found")
        assert harness.controller.streamActive is False
        assert harness.controller.errorText == "Voice 'X' not found"
        assert harness.sink.calls[-1] == "stop"

    def test_new_generation_stops_or_restarts_previous_sink_session(self, harness: Harness) -> None:
        harness.controller.generateStream("first", "")
        first = harness.worker.submitted[-1]
        transport = first.live_transport
        assert transport is not None
        transport.put(memoryview(bytes(28_800)))
        harness.controller._stream_playback.notify_transport_available()

        # A foreground generate retires the live session.
        harness.controller.generate("second", "")
        assert harness.sink.calls[-1] == "stop"
        assert harness.controller.streamActive is False
        assert harness.worker.submitted[-1].request.mode == "stream"

        # A follow-up generateStream restarts it.
        harness.controller.generateStream("third", "")
        third = harness.worker.submitted[-1]
        third_transport = third.live_transport
        assert third_transport is not None
        third_transport.put(memoryview(bytes(28_800)))
        harness.controller._stream_playback.notify_transport_available()
        assert harness.sink.calls == ["start", "stop", "start"]
        assert harness.controller.streamActive is True
        assert harness.worker.submitted[-1].request.mode == "stream"

        # A completed session's drain window never leaks into the new one:
        # done keeps streamActive (the margin), the next generation disarms
        # the stale timer without dropping the new session.
        harness.worker.complete_last(make_artifact(harness.tmp_path / "third.wav", third.id))
        assert harness.controller.streamActive is True
        harness.controller.generateStream("fourth", "")
        assert harness.controller.streamActive is True
        assert harness.controller._stream_drain_timer.isActive() is False
        QCoreApplication.instance().processEvents()  # type: ignore[union-attr]
        assert harness.controller.streamActive is True

    def test_failing_sink_factory_surfaces_error_but_keeps_artifact(
        self, harness: Harness, tmp_path: Path
    ) -> None:
        harness.failing_sink_factory = FailingSinkFactory()
        harness.controller.generateStream("hi", "")
        job = harness.worker.submitted[-1]
        assert "không phát được âm thanh" in harness.controller.errorText
        harness.worker.complete_last(make_artifact(tmp_path / "fallback.wav", job.id))
        assert harness.controller.hasArtifact is True
        assert harness.controller.busy is False
        assert harness.controller.streamActive is False
        assert harness.failing_sink_factory.calls >= 1

        # No live transport is attached when the sink factory fails; the
        # completed artifact remains exportable.
        harness.controller.generateStream("again", "")
        job = harness.worker.submitted[-1]
        assert job.live_transport is None
        artifact = make_artifact(tmp_path / "artifact.wav", job.id)
        harness.worker.complete_last(artifact)
        assert harness.controller.hasArtifact
        assert harness.controller.exportWav(str(tmp_path / "copied.wav"))

    def test_stream_player_lazy_and_attaches_bounded_transport(self, harness: Harness) -> None:
        assert harness.controller._stream_playback is None
        harness.controller.generateStream("Xin chào", "Minh Đức")
        (job,) = harness.worker.submitted
        assert isinstance(harness.controller._stream_playback, StreamPlaybackController)
        assert job.request.mode == "stream"
        assert job.artifact_path == harness.controller._artifact_store.allocate(job.id)
        assert job.live_transport is not None
        harness.worker.chunk_ready.emit(JobChunk(job.id, sample_count=16, peak=0.0))
        assert harness.controller.streamLevel == pytest.approx(0.0)
        harness.worker.chunk_last(np.full(16, 0.5, dtype=np.float32))
        assert harness.controller.streamLevel == pytest.approx(0.5)
        assert harness.controller.playbackState == "generating"

        harness.controller.cancel()
        assert harness.worker.cancelled_job_ids == [job.id]
        assert job.live_transport.available_bytes() == 0

    def test_completed_live_session_keeps_draining_margin_with_buffered_transport(
        self, harness: Harness, tmp_path: Path
    ) -> None:
        harness.controller.generateStream("hi", "")
        job = harness.worker.submitted[-1]
        transport = job.live_transport
        assert transport is not None
        transport.put(memoryview(bytes(28_800)))
        harness.controller._stream_playback.notify_transport_available()

        harness.worker.complete_last(make_artifact(tmp_path / "live.wav", job.id))

        assert harness.controller.playbackState == "draining"
        assert harness.controller._stream_drain_timer.isActive()

        # The drain waits out a backlog while it still plays: each timer tick
        # re-arms while buffered_drain_ms shrinks; a stalled sink ends it.
        estimates = iter([100, 100])
        player = harness.controller._stream_playback
        player.buffered_drain_ms = lambda: next(estimates)  # type: ignore[method-assign]
        harness.controller._on_stream_drain_finished()  # still playing: 150 → 100
        assert harness.controller.playbackState == "draining"
        assert harness.controller._stream_drain_timer.isActive()
        harness.controller._on_stream_drain_finished()  # no progress: a stalled sink
        assert harness.controller.playbackState == "idle"
        assert harness.controller.streamActive is False
        del player.buffered_drain_ms  # restore the real implementation

        # A runtime sink failure discards the transport yet keeps the
        # completed artifact terminal.
        harness.controller.generateStream("hi", "")
        job = harness.worker.submitted[-1]
        transport = job.live_transport
        assert transport is not None
        transport.put(memoryview(bytes(28_800)))
        harness.controller._stream_playback.notify_transport_available()
        harness.controller._stream_playback._on_sink_error("FatalError")
        transport.put(memoryview(bytes(28_800)))
        harness.controller._stream_playback.notify_transport_available()

        harness.worker.complete_last(make_artifact(tmp_path / "fallback.wav", job.id))

        assert transport.available_bytes() == 0
        assert harness.controller.streamActive is False
        assert harness.controller.hasArtifact is True


class TestReplay:
    @staticmethod
    def finish_generation(harness: Harness, samples: int = 960) -> SynthesisArtifact:
        harness.controller.generateStream("hi", "")
        job = harness.worker.submitted[-1]
        artifact = make_artifact(harness.tmp_path / f"{job.id}.wav", job.id, samples)
        harness.worker.complete_last(artifact)
        return artifact

    def test_replay_failure_modes_surface_error_and_reset(self, harness: Harness) -> None:
        # No audio at all.
        harness.controller.replay()
        assert "Chưa có gì để phát" in harness.controller.errorText
        assert harness.controller.replayActive is False

        # With an artifact but no file player attached, replay still fails.
        self.finish_generation(harness)
        harness.controller.replay()
        assert harness.controller.replayActive is False
        assert "không phát được âm thanh" in harness.controller.errorText

        # A player that refuses the file must also reset replay state.
        class RefusingPlayback(FakeFilePlayback):
            def play(self, path, on_released=None) -> bool:
                return False

        harness.controller.attach_file_playback(RefusingPlayback())
        assert harness.controller.replay() is False
        assert harness.controller.replayActive is False
        assert "không phát được âm thanh" in harness.controller.errorText

    def test_back_to_back_previews_use_unique_names_and_clean_up(
        self, harness: Harness, tmp_path: Path
    ) -> None:
        payload = {
            "op": "denoise",
            "audio": np.full(44_100, 0.25, dtype=np.float32),
            "sample_rate": 44_100,
        }
        harness.controller.denoisePreview("/clip.wav")
        harness.worker.complete_last(dict(payload), "cloning")
        first = Path(harness.controller.previewPath)
        assert first.is_file()
        harness.controller.denoisePreview("/clip.wav")
        harness.worker.complete_last(dict(payload), "cloning")
        second = Path(harness.controller.previewPath)
        assert second.is_file()
        assert second != first  # no fixed-name replace race under a held file
        assert not first.exists()  # superseded preview removed best-effort

    def test_replay_stops_on_new_generation_and_on_shutdown(self, harness: Harness) -> None:
        first = self.finish_generation(harness)
        playback = FakeFilePlayback()
        harness.controller.attach_file_playback(playback)
        harness.controller.replay()
        # New generation stops the player; the prior managed artifact remains.
        harness.controller.generateStream("again", "")
        assert harness.controller.replayActive is False
        assert harness.controller.hasArtifact is True
        assert first.path.exists()  # prior managed artifact remains until replacement/release
        assert playback.stops == 1

        # Finish the replacement, restart replay, then shutdown: the player
        # stops and the artifact is released only when the player lets go.
        job = harness.worker.submitted[-1]
        artifact = make_artifact(harness.tmp_path / f"{job.id}.wav", job.id, 960)
        harness.worker.complete_last(artifact)
        playback2 = FakeFilePlayback()
        harness.controller.attach_file_playback(playback2)
        harness.controller.replay()
        assert playback2.played == [str(artifact.path)]  # plays the artifact, never a temp rewrite
        harness.controller.shutdown()
        assert harness.controller.replayActive is False
        assert playback2.stops == 1
        assert callable(playback2.on_released)
        playback2.on_released()
        assert harness.controller._artifact_store._protected[str(artifact.path)] == 0
        assert artifact.path.exists()

    def test_player_signals_only_apply_during_replay(self, harness: Harness) -> None:
        """Stray player signals without an active replay are ignored; the same
        error signal mid-replay stops the player."""
        playback = FakeFilePlayback()
        harness.controller.attach_file_playback(playback)
        playback.finished.emit()
        assert harness.controller.replayActive is False

        # After generation, a stray error signal still must not touch replay.
        self.finish_generation(harness)
        playback = FakeFilePlayback()
        harness.controller.attach_file_playback(playback)
        playback.errorTextChanged.emit()
        assert harness.controller.replayActive is False
        assert playback.stops == 0

        # The identical signal mid-replay ends it.
        harness.controller.replay()
        playback.errorTextChanged.emit()
        assert harness.controller.replayActive is False
        assert playback.stops == 1

    def test_replay_protects_retired_artifact_until_player_releases_it(
        self, harness: Harness, tmp_path: Path
    ) -> None:
        harness.controller.generate("first", "")
        first_job = harness.worker.submitted[-1]
        first = make_artifact(tmp_path / "first.wav", first_job.id)
        harness.worker.complete_last(first)
        playback = FakeFilePlayback()
        harness.controller.attach_file_playback(playback)
        harness.controller.replay()
        assert playback.played == [str(first.path)]

        harness.controller.generate("second", "")
        second_job = harness.worker.submitted[-1]
        second = make_artifact(tmp_path / "second.wav", second_job.id)
        harness.worker.complete_last(second)
        assert first.path.exists()

        assert callable(playback.on_released)
        playback.on_released()
        assert not first.path.exists()
        assert second.path.exists()

    def test_replay_uses_artifact_duration_and_stops_player(
        self, harness: Harness, tmp_path: Path
    ) -> None:
        harness.controller.generate("hi", "")
        job = harness.worker.submitted[-1]
        artifact = make_artifact(tmp_path / "job.wav", job.id, samples=24_000)
        harness.worker.complete_last(artifact)
        playback = FakeFilePlayback()
        harness.controller.attach_file_playback(playback)

        harness.controller.replay()

        assert harness.controller.replayActive is True
        assert harness.controller.replayDurationMs == 500
        harness.controller._set_replay_position(0.5)
        harness.controller.stopReplay()
        assert playback.stops == 1
        assert harness.controller.replayPosition == 0.0
        assert not harness.controller._replay_pos_timer.isActive()

    def test_external_playback_replacement_clears_matching_artifact_replay(
        self, harness: Harness, tmp_path: Path
    ) -> None:
        harness.controller.generate("hi", "")
        job = harness.worker.submitted[-1]
        artifact = make_artifact(tmp_path / "job.wav", job.id, samples=24_000)
        harness.worker.complete_last(artifact)
        playback = FakeFilePlayback()
        harness.controller.attach_file_playback(playback)
        harness.controller.replay()
        harness.controller._set_replay_position(0.5)

        playback.on_released()

        assert harness.controller.replayActive is False
        assert harness.controller.replayPosition == 0.0
        assert harness.controller.replayDurationMs == 0
        assert playback.stops == 0
        assert harness.controller._artifact_store._protected[str(artifact.path)] == 0


class TestWaveformVisualization:
    def test_envelope_computed_on_done(self, harness: Harness, tmp_path: Path) -> None:
        harness.controller.generateStream("hi", "")
        job = harness.worker.submitted[-1]
        path = write_wav_file(
            np.concatenate(
                [np.full(2_400, 0.5, dtype=np.float32), np.zeros(2_400, dtype=np.float32)]
            ),
            tmp_path / "envelope.wav",
        )
        artifact = SynthesisArtifact(job.id, path, 48_000, 4_800, 100)
        harness.worker.complete_last(artifact)
        envelope = harness.controller.waveformEnvelope
        assert len(envelope) <= 160
        assert max(envelope) == pytest.approx(1.0)
        assert min(envelope) == pytest.approx(0.0)
        assert envelope[0] == pytest.approx(1.0)
        assert envelope[-1] == pytest.approx(0.0)

    def test_envelope_computed_from_current_artifact_and_constant_audio_fills(
        self, harness: Harness, tmp_path: Path
    ) -> None:
        harness.controller.generate("hi", "")
        job = harness.worker.submitted[-1]
        artifact = make_artifact(tmp_path / "wave.wav", job.id, samples=4_800)
        harness.worker.complete_last(artifact)
        assert harness.controller.waveformEnvelope

        # Constant audio normalizes to a full-scale envelope.
        harness.controller.generateStream("hi", "")
        job = harness.worker.submitted[-1]
        harness.worker.complete_last(
            make_artifact(harness.tmp_path / "constant.wav", job.id, 4_800)
        )
        assert all(value == pytest.approx(1.0) for value in harness.controller.waveformEnvelope)

    def test_envelope_cleared_when_new_generation_starts(
        self, harness: Harness, tmp_path: Path
    ) -> None:
        first = TestReplay.finish_generation(harness, samples=4_800)
        assert harness.controller.waveformEnvelope
        harness.controller.generateStream("again", "")
        assert harness.controller.waveformEnvelope  # artifact A remains visible while B generates
        second = harness.worker.submitted[-1]
        harness.worker.complete_last(make_artifact(tmp_path / "replacement.wav", second.id, 480))
        assert harness.controller.artifactPath != str(first.path)

    def test_replay_position_tracks_only_the_own_player(self, harness: Harness) -> None:
        TestReplay.finish_generation(harness)
        playback = FakeFilePlayback()
        harness.controller.attach_file_playback(playback)
        # Foreign playback signals (no replay active) are ignored.
        playback.durationChanged.emit(90_000)
        playback.positionChanged.emit(45_000)
        assert harness.controller.replayPosition == 0.0
        assert harness.controller.replayDurationMs == 0

        # The own player's duration and position mirror through the controller.
        harness.controller.replay()
        assert harness.controller.replayDurationMs == 20
        playback.durationChanged.emit(60_000)
        assert harness.controller.replayDurationMs == 60_000
        playback.positionChanged.emit(30_000)
        assert harness.controller.replayPosition == pytest.approx(0.5)
        playback.finished.emit()
        assert harness.controller.replayActive is False
        assert harness.controller.replayPosition == 0.0

    def test_stale_waveform_callback_cannot_replace_new_artifact(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        pending = []

        def defer(work, done, _parent):
            pending.append((work, done))

        h = Harness(tmp_path)
        h.controller._run_bg = defer
        h.controller.generate("first", "")
        first = h.worker.submitted[-1]
        h.worker.complete_last(make_artifact(tmp_path / "first.wav", first.id))
        h.controller.generate("second", "")
        second = h.worker.submitted[-1]
        h.worker.complete_last(make_artifact(tmp_path / "second.wav", second.id))

        first_work, first_done = pending.pop(0)
        first_done(first_work())
        assert h.controller.waveformEnvelope == []
        second_work, second_done = pending.pop(0)
        second_done(second_work())
        assert h.controller.waveformEnvelope


class TestModelsMissingFlag:
    def test_non_marker_errors_leave_flag_false(self, harness: Harness) -> None:
        assert harness.controller.modelsMissing is False
        harness.controller.generate("hi", "")
        harness.worker.fail_last("Voice 'X' not found")
        assert harness.controller.modelsMissing is False

        fired: list[bool] = []
        harness.controller.cancelled.connect(lambda: fired.append(True))
        harness.controller.generate("hi", "")
        harness.worker.fail_last(CANCELLED_MESSAGE)
        assert harness.controller.modelsMissing is False
        assert harness.controller.errorText == ""
        assert fired == [True]

        # The marker error arms the flag; the next submit clears it; a repeat
        # marker error re-arms it.
        harness.controller.generate("hi", "")
        harness.worker.fail_last(MODELS_MISSING_MESSAGE)
        assert harness.controller.modelsMissing is True
        assert harness.controller.errorText.startswith(MODELS_MISSING_MARKER)
        assert FETCH_MODELS_COMMAND in harness.controller.errorText
        assert harness.controller.busy is False

        harness.controller.generate("again", "")
        assert harness.controller.modelsMissing is False
        harness.worker.fail_last(MODELS_MISSING_MESSAGE)
        assert harness.controller.modelsMissing is True


class TestAudioAvailability:
    @staticmethod
    def make_controller(qcoreapp: Any, tmp_path: Path, probe: Any) -> AppController:
        del qcoreapp
        return AppController(
            data_dir=tmp_path,
            catalog=lambda: [],
            saved_names=lambda _voices_dir: [],
            audio_probe=probe,
        )

    @pytest.mark.parametrize("probe_result", [False, True], ids=["unavailable", "available"])
    def test_audio_probe_lazy_first_read_and_cached(
        self, qcoreapp: Any, tmp_path: Path, probe_result: bool
    ) -> None:
        calls: list[int] = []

        def probe() -> bool:
            calls.append(1)
            return probe_result

        controller = self.make_controller(qcoreapp, tmp_path, probe)
        assert calls == []  # lazy: construction never probes
        assert controller.audioAvailable is probe_result
        assert len(calls) == 1
        assert controller.audioAvailable is probe_result
        assert len(calls) == 1  # cached

    def test_refresh_reprobes_and_notifies_unconditionally(
        self, qcoreapp: Any, tmp_path: Path
    ) -> None:
        state = {"available": True}
        calls: list[int] = []

        def probe() -> bool:
            calls.append(1)
            return state["available"]

        controller = self.make_controller(qcoreapp, tmp_path, probe)
        assert controller.audioAvailable is True
        notified: list[bool] = []
        controller.audioAvailableChanged.connect(lambda: notified.append(True))
        state["available"] = False
        controller.refreshAudioAvailability()
        assert len(calls) == 2
        assert controller.audioAvailable is False
        assert notified == [True]
        state["available"] = True
        controller.refreshAudioAvailability()
        assert controller.audioAvailable is True
        assert len(calls) == 3
        assert notified == [True, True]

        # A probe that raises is treated as unavailable, never a crash.
        controller = self.make_controller(
            qcoreapp, tmp_path, lambda: (_ for _ in ()).throw(RuntimeError("device gone"))
        )
        assert controller.audioAvailable is False


def test_worker_thread_safety_smoke(qcoreapp, tmp_path: Path) -> None:
    from vienetts_app.workers.inference_worker import InferenceWorker

    class StreamFakeEngine(FakeEngine):
        def infer_stream(self, text, voice=None, **kw):
            yield np.full(2_000, 0.1, dtype=np.float32)
            yield np.full(1_200, -0.2, dtype=np.float32)

    worker = InferenceWorker(StreamFakeEngine())
    harness = Harness(tmp_path)
    harness.controller._worker = worker
    harness.controller._engine = worker.engine
    harness.controller._connect_worker(worker)
    worker.start()
    try:
        harness.controller.generateStream("threaded", "")
        assert wait_until(lambda: harness.controller.hasArtifact and not harness.controller.busy)
        assert harness.controller.hasArtifact is True
        assert harness.controller.busy is False
    finally:
        worker.stop()


class TestBgOpsAsync:
    """Production wiring: import/export run on the global thread pool."""

    def test_file_io_runs_on_pool_and_lands_via_queued_signal(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        controller = AppController(data_dir=tmp_path)  # real bg_runner
        doc = tmp_path / "note.txt"
        doc.write_text("nhập bất đồng bộ", encoding="utf-8")
        got: dict[str, str] = {}
        controller.documentImported.connect(lambda p, t: got.update(path=p, text=t))
        assert controller.importDocument(str(doc)) is True
        assert controller.importing is True  # busy until delivery lands
        assert wait_until(lambda: bool(got), timeout=5.0)
        qcoreapp.processEvents()
        assert wait_until(lambda: controller.importing is False, timeout=5.0)
        qcoreapp.processEvents()
        assert got["text"] == "nhập bất đồng bộ"

        # Export: same pool semantics, landing on exportFinished.
        from vienetts_app.core.audio import read_wav

        controller = AppController(data_dir=tmp_path)
        target = tmp_path / "async.wav"
        done: list[bool] = []
        controller.exportFinished.connect(lambda _p, ok: done.append(ok))
        # No audio yet → fast-fail, nothing queued.
        assert controller.exportWav(str(target)) is False
        # Hand it a committed artifact directly (generate path is covered elsewhere).
        controller._current_artifact = make_artifact(tmp_path / "async-source.wav", "a" * 32, 4_800)
        assert controller.exportWav(str(target)) is True
        assert controller.exporting is True
        assert wait_until(lambda: bool(done), timeout=5.0)
        qcoreapp.processEvents()
        assert done == [True]
        assert wait_until(lambda: controller.exporting is False, timeout=5.0)
        data, sr = read_wav(target)
        assert sr == 48_000 and len(data) == 4_800


class _CountingRunner:
    """``run_sync`` that counts the ops handed to the controller's bg runner."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, work, on_done, parent, *, on_error=None) -> None:
        self.calls += 1
        run_sync(work, on_done, parent, on_error=on_error)


class _WorkerThreadRunner:
    """bg runner whose work runs on a real worker thread (joined, then delivered).

    ``progress_first`` pumps the GUI thread's queued events — the relayed
    progress ticks — before ``on_done``, the production order. Without it the
    op finishes first, so every tick still queued arrives late.
    """

    def __init__(self) -> None:
        self.progress_first = True
        self.worker_idents: list[int] = []

    def __call__(self, work, on_done, _parent, *, on_error=None) -> None:
        box: dict[str, Any] = {}

        def run() -> None:
            self.worker_idents.append(threading.get_ident())
            try:
                box["result"] = work()
            except Exception as exc:  # noqa: BLE001 - delivered like the pool does
                box["error"] = exc

        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
        if self.progress_first:
            QCoreApplication.sendPostedEvents()
        if "error" in box:
            on_error(box["error"])
        else:
            on_done(box["result"])
        QCoreApplication.sendPostedEvents()


def _ffmpeg_status(*, managed: bool, downloadable: bool = True) -> Any:
    exe = Path("/managed/bin/ffmpeg") if managed else None
    return ai_models.FfmpegRuntimeStatus(
        cell="linux-x64",
        downloadable=downloadable,
        managed=managed,
        ffmpeg=exe,
        ffprobe=exe.with_name("ffprobe") if exe else None,
        version="7.1.1" if managed else "",
        note="" if downloadable else "Gói ffmpeg dựng sẵn cho linux-x64 chưa được phát hành",
    )


class TestAiDubbingRuntimeSurface:
    """Settings › AI dubbing: backend availability, optional models, managed ffmpeg."""

    def test_asr_backends_follow_faster_whisper_availability(
        self, qcoreapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_find_spec = importlib.util.find_spec
        installed = {"faster_whisper": False}

        def find_spec(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "faster_whisper":
                return importlib.machinery.ModuleSpec(name, None) if installed[name] else None
            return real_find_spec(name, *args, **kwargs)

        monkeypatch.setattr(importlib.util, "find_spec", find_spec)
        write_settings_file(tmp_path, asr_backend="faster_whisper")
        missing = AppController(data_dir=tmp_path, bg_runner=run_sync)
        assert _qml_read(missing, "asrBackends") == ["auto", "whisper_cpp", "openai_api"]
        # The stored choice resolves to auto (what ASR then runs) with a note,
        # and stays on disk for a build that ships the module.
        assert missing.asrBackend == "auto"
        assert "faster-whisper" in missing.asrBackendNote
        missing.asrBackend = "faster_whisper"
        assert "faster-whisper" in missing.errorText
        stored = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert stored["asr_backend"] == "faster_whisper"
        missing.asrBackend = "whisper_cpp"
        assert (missing.asrBackend, missing.asrBackendNote) == ("whisper_cpp", "")

        installed["faster_whisper"] = True
        write_settings_file(tmp_path, asr_backend="faster_whisper")
        present = AppController(data_dir=tmp_path, bg_runner=run_sync)
        assert present.asrBackends == ["auto", "faster_whisper", "whisper_cpp", "openai_api"]
        assert (present.asrBackend, present.asrBackendNote) == ("faster_whisper", "")

    def test_asr_model_falls_back_to_the_settings_default(self, qcoreapp, tmp_path: Path) -> None:
        # An unknown stored id and a cleared field both mean the Settings
        # default (the large-v3-turbo Q5_0 GGUF), never the old "base".
        write_settings_file(tmp_path, asr_model="whisper-nonexistent")
        controller = AppController(data_dir=tmp_path, bg_runner=run_sync)
        assert controller.asrModel == "large-v3-turbo"
        controller.asrModel = "base"
        assert controller.asrModel == "base"
        controller.asrModel = "  "
        stored = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert (controller.asrModel, stored["asr_model"]) == ("large-v3-turbo", "large-v3-turbo")

    def test_whisper_cpp_runtime_note_guides_only_without_a_pack_or_cli(
        self, qcoreapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # An unpublished macOS cell's Homebrew guidance shows before any
        # install attempt; a found whisper-cli or a published pack clears it.
        unpublished = ai_models.WhisperCppRuntimeVariant(
            "cpu",
            "CPU",
            "",
            cell="macos-x64-cpu",
            unavailable_reason=ai_models.WHISPER_CPP_HOMEBREW_HINT,
        )
        variants = {"cpu": unpublished}
        cli: dict[str, Path | None] = {"path": None}
        monkeypatch.setattr(ai_models, "available_whisper_cpp_variants", lambda: dict(variants))
        monkeypatch.setattr(ai_models, "default_whisper_cpp_variant", lambda: "cpu")
        monkeypatch.setattr(ai_models, "resolve_whisper_cpp_cli", lambda data_dir=None: cli["path"])
        controller = AppController(data_dir=tmp_path, bg_runner=run_sync)
        assert controller.whisperCppRuntimeNote == ai_models.WHISPER_CPP_HOMEBREW_HINT
        cli["path"] = tmp_path / "whisper-cli"
        controller.refreshAsrRuntimeStatus()
        assert controller.whisperCppRuntimeNote == ""
        cli["path"] = None
        variants["cpu"] = replace(
            unpublished, url="https://example.com/whisper.tar.xz", unavailable_reason=""
        )
        controller.refreshAsrRuntimeStatus()
        assert controller.whisperCppRuntimeNote == ""

    def test_asr_setup_hint_says_what_transcription_lacks(
        self, qcoreapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state: dict[str, Any] = {"cli": False, "models": set(), "faster_whisper": False}
        monkeypatch.setattr(
            ai_models,
            "resolve_whisper_cpp_cli",
            lambda data_dir=None: tmp_path / "whisper-cli" if state["cli"] else None,
        )
        monkeypatch.setattr(
            ai_models,
            "resolve_asr_model_path",
            lambda model_id, data_dir: tmp_path / "m.bin" if model_id in state["models"] else None,
        )
        real_find_spec = importlib.util.find_spec

        def find_spec(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "faster_whisper":
                present = state["faster_whisper"]
                return importlib.machinery.ModuleSpec(name, None) if present else None
            return real_find_spec(name, *args, **kwargs)

        monkeypatch.setattr(importlib.util, "find_spec", find_spec)
        controller = AppController(data_dir=tmp_path, bg_runner=run_sync)
        changes: list[str] = []
        controller.asrReadinessChanged.connect(lambda: changes.append(controller.asrSetupHint))

        # Nothing local and no opt-in: both missing pieces + where to fix them.
        hint = controller.asrSetupHint
        assert "whisper.cpp" in hint and "mô hình Whisper" in hint
        assert "Cài đặt › Mô hình" in hint and "Cho phép dự phòng đám mây" in hint
        # The opt-in needs a Whisper API URL; with both, auto mode uploads.
        controller.asrCloudFallback = True
        assert "URL Whisper API" in controller.asrSetupHint
        controller.asrApiBaseUrl = "https://asr.example.com/v1"
        assert controller.asrSetupHint == ""
        controller.asrCloudFallback = False
        # whisper-cli found: only the model is missing; ANY installed catalog
        # model runs (auto falls back to it), not just the configured one.
        state["cli"] = True
        controller.refreshAsrRuntimeStatus()
        hint = controller.asrSetupHint
        assert "whisper.cpp" not in hint and "mô hình Whisper" in hint
        state["models"] = {"tiny"}
        controller.refreshAsrRuntimeStatus()
        assert controller.asrSetupHint == ""
        # An explicit whisper.cpp backend never falls back to the cloud.
        state["cli"] = False
        controller.refreshAsrRuntimeStatus()
        controller.asrBackend = "whisper_cpp"
        controller.asrCloudFallback = True
        hint = controller.asrSetupHint
        assert "whisper.cpp" in hint and "dự phòng" not in hint
        controller.asrBackend = "openai_api"
        assert controller.asrSetupHint == ""
        assert changes and changes[-1] == ""

        # faster-whisper importable: auto mode can run it.
        state.update(cli=False, models=set(), faster_whisper=True)
        write_settings_file(tmp_path)
        fw = AppController(data_dir=tmp_path, bg_runner=run_sync)
        assert fw.asrSetupHint == ""

    def test_audio_model_slots_run_off_thread_report_status_and_gate(
        self, qcoreapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        silero, speaker = ai_models.SILERO_VAD_MODEL_ID, ai_models.SPEAKER_EMBEDDING_MODEL_ID
        runner = _CountingRunner()
        controller = AppController(data_dir=tmp_path, bg_runner=runner)
        rows = _qml_read(controller, "audioModels")
        assert [r["id"] for r in rows] == [spec.id for spec in ai_models.audio_model_catalog()]
        assert not any(r["installed"] or r["busy"] for r in rows)

        during: list[tuple[str, bool]] = []

        def fake_download(model_id, data_dir, *, progress_cb=None, cancel_check=None):
            spec = ai_models.AUDIO_MODELS[model_id]
            during.append((controller.audioModelBusyId, cancel_check()))
            for step in range(1, 201):
                progress_cb(step / 200)
            target = Path(data_dir) / "models" / spec.subdir / spec.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("wb") as fh:
                fh.truncate(spec.size_bytes)  # sparse: "installed" is a size check
            return target

        monkeypatch.setattr(ai_models, "download_audio_model", fake_download)
        # First read populated the cache off-thread (1 scan); unknown id starts no job.
        initial_calls = runner.calls
        assert initial_calls == 1
        assert controller.downloadAudioModel("not-in-catalog") is False
        assert "not-in-catalog" in controller.audioModelStatus and runner.calls == initial_calls

        structural: list[int] = []
        controller.audioModelsChanged.connect(lambda: structural.append(1))
        assert controller.downloadAudioModel(silero) is True
        assert runner.calls == initial_calls + 1 and during == [(silero, False)]
        rows = {r["id"]: r for r in controller.audioModels}
        assert rows[silero]["installed"] is True and rows[silero]["busy"] is False
        assert (controller.audioModelBusyId, controller.audioModelProgress) == ("", 1.0)
        assert "silero_vad.onnx" in controller.audioModelStatus
        assert len(structural) == 2  # start + finish; progress ticks never rebuild rows

        def failing(model_id, data_dir, **_kw):
            raise ai_models.AiModelInstallError("Tệp tải về không khớp SHA-256.")

        monkeypatch.setattr(ai_models, "download_audio_model", failing)
        assert controller.downloadAudioModel(speaker) is True
        assert "SHA-256" in controller.audioModelStatus
        assert (controller.audioModelBusyId, controller.audioModelProgress) == ("", 0.0)

        assert controller.removeAudioModel(silero) is True
        assert runner.calls == initial_calls + 3
        assert not {r["id"]: r for r in controller.audioModels}[silero]["installed"]
        assert controller.removeAudioModel(silero) is True  # nothing there: reported
        assert controller.audioModelStatus != ""

        # One audio-model op at a time: a second download or a remove is
        # refused while one is in flight.
        deferred = _DeferredBackground()
        controller._run_bg = deferred
        monkeypatch.setattr(ai_models, "download_audio_model", fake_download)
        assert controller.downloadAudioModel(speaker) is True
        assert controller.downloadAudioModel(silero) is False
        assert controller.removeAudioModel(speaker) is False
        assert {r["id"]: r for r in controller.audioModels}[speaker]["busy"] is True
        deferred.complete()
        assert {r["id"]: r for r in controller.audioModels}[speaker]["installed"] is True

    def test_ffmpeg_runtime_slots_install_remove_and_guidance(
        self, qcoreapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state = {"managed": False, "downloadable": True}
        monkeypatch.setattr(
            ai_models,
            "ffmpeg_runtime_status",
            lambda _data_dir: _ffmpeg_status(
                managed=state["managed"], downloadable=state["downloadable"]
            ),
        )
        installs: list[Path] = []

        def fake_install(data_dir, *, progress_cb=None, cancel_check=None):
            installs.append(Path(data_dir))
            if cancel_check():
                raise ai_models.AiModelDownloadCancelled("Đã huỷ cài đặt ffmpeg.")
            progress_cb(0.5)
            state["managed"] = True
            return Path("/managed/bin/ffmpeg")

        def fake_remove(_data_dir):
            state["managed"] = False
            return True

        monkeypatch.setattr(ai_models, "install_ffmpeg_runtime", fake_install)
        monkeypatch.setattr(ai_models, "remove_ffmpeg_runtime", fake_remove)
        runner = _CountingRunner()
        controller = AppController(data_dir=tmp_path, bg_runner=runner)
        status = _qml_read(controller, "ffmpegRuntimeStatus")
        assert (status["managed"], status["downloadable"], status["available"]) == (
            False,
            True,
            False,
        )

        # Initial ffmpegRuntimeStatus read runs its first probe off-thread.
        initial_calls = runner.calls
        assert initial_calls == 1
        changes: list[int] = []
        controller.ffmpegRuntimeChanged.connect(lambda: changes.append(1))
        assert controller.installFfmpegRuntime() is True
        assert installs == [tmp_path] and runner.calls == initial_calls + 1
        status = controller.ffmpegRuntimeStatus
        assert (status["managed"], status["available"], status["version"]) == (True, True, "7.1.1")
        assert status["ffmpeg"].endswith("ffmpeg") and status["cell"] == "linux-x64"
        assert (controller.ffmpegRuntimeBusy, controller.ffmpegRuntimeProgress) == (False, 1.0)
        assert "7.1.1" in controller.ffmpegRuntimeMessage
        assert len(changes) == 2  # start + finish

        assert controller.removeFfmpegRuntime() is True
        assert (
            runner.calls == initial_calls + 2 and controller.ffmpegRuntimeStatus["managed"] is False
        )

        def failing(_data_dir, **_kw):
            raise ai_models.AiModelInstallError("Gói ffmpeg tải về thiếu bộ mã hoá libx264.")

        monkeypatch.setattr(ai_models, "install_ffmpeg_runtime", failing)
        assert controller.installFfmpegRuntime() is True
        assert "libx264" in controller.ffmpegRuntimeMessage
        assert (controller.ffmpegRuntimeBusy, controller.ffmpegRuntimeProgress) == (False, 0.0)

        # An unpublished cell is guidance only: never an install attempt.
        state["downloadable"] = False
        controller.refreshFfmpegRuntimeStatus()
        calls_after_refresh = runner.calls
        assert controller.ffmpegRuntimeStatus["note"].startswith("Gói ffmpeg")
        assert controller.installFfmpegRuntime() is False
        assert controller.ffmpegRuntimeMessage == controller.ffmpegRuntimeStatus["note"]
        assert runner.calls == calls_after_refresh

        # Install and remove share one lane; quitting the app cancels the
        # download in flight (an internal teardown does not).
        state["downloadable"] = True
        controller.refreshFfmpegRuntimeStatus()
        monkeypatch.setattr(ai_models, "install_ffmpeg_runtime", fake_install)
        deferred = _DeferredBackground()
        controller._run_bg = deferred
        assert controller.installFfmpegRuntime() is True
        assert controller.ffmpegRuntimeBusy is True
        assert controller.installFfmpegRuntime() is False
        assert controller.removeFfmpegRuntime() is False
        controller.shutdown(drain_pool=False)
        assert deferred.calls[0][0]() is not None  # still installs
        controller.shutdown()
        work, _done, on_error = deferred.calls.pop(0)
        with pytest.raises(ai_models.AiModelDownloadCancelled) as cancelled:
            work()
        on_error(cancelled.value)
        assert controller.ffmpegRuntimeBusy is False
        assert "huỷ" in controller.ffmpegRuntimeMessage

    def test_audiocpp_runtime_download_accepts_cuda_builds(
        self, qcoreapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        offered = dict.fromkeys(("cpu", "vulkan", "cuda12.4", "cuda13.3"))
        monkeypatch.setattr(ai_models, "available_audiocpp_variants", lambda: offered)
        monkeypatch.setattr(ai_models, "is_audiocpp_installed", lambda _data_dir=None: False)
        requested: list[str] = []

        def fake_runtime(data_dir, *, variant="", progress_cb=None, **_kw):
            requested.append(variant)
            return Path(data_dir) / "audiocpp_cli"

        monkeypatch.setattr(ai_models, "download_audiocpp_runtime", fake_runtime)
        monkeypatch.setattr(
            ai_models,
            "download_diarization_model",
            lambda model_id, data_dir, **_kw: Path(data_dir) / f"{model_id}.gguf",
        )
        controller = AppController(data_dir=tmp_path, bg_runner=run_sync)
        controller.diarizationDevice = "cuda"
        assert controller.diarizationDevice == "cuda"
        # The "cuda" alias (newest build the driver runs), an explicit build,
        # and the model download's runtime step all reach the installer.
        assert controller.downloadAudiocppRuntime() is True
        assert controller.downloadAudiocppRuntime("cuda12.4") is True
        assert controller.downloadDiarizationModel() is True
        assert requested == ["cuda", "cuda12.4", "cuda"]

        # Without an NVIDIA driver no CUDA build is offered: refused with a
        # reason, nothing downloaded.
        offered.pop("cuda12.4")
        offered.pop("cuda13.3")
        assert controller.downloadAudiocppRuntime() is False
        assert "cuda" in controller.diarizationDownloadStatus
        assert controller.downloadAudiocppRuntime("cuda13.3") is False
        assert "cuda13.3" in controller.diarizationDownloadStatus
        assert requested == ["cuda", "cuda12.4", "cuda"]

    def test_download_progress_reaches_gui_thread_throttled_and_late_ticks_drop(
        self, qcoreapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_download(*_args, progress_cb=None, **_kw):
            for step in range(1, 501):
                progress_cb(step / 500)
            target = tmp_path / "fake.bin"
            target.write_bytes(b"ok")
            return target

        for name in (
            "download_asr_model",
            "download_diarization_model",
            "download_audio_model",
            "install_ffmpeg_runtime",
        ):
            monkeypatch.setattr(ai_models, name, fake_download)
        monkeypatch.setattr(ai_models, "is_whisper_cpp_installed", lambda _data_dir=None: True)
        monkeypatch.setattr(ai_models, "is_audiocpp_installed", lambda _data_dir=None: True)
        monkeypatch.setattr(
            ai_models, "ffmpeg_runtime_status", lambda _data_dir: _ffmpeg_status(managed=False)
        )
        runner = _WorkerThreadRunner()
        controller = AppController(data_dir=tmp_path, bg_runner=runner)
        ops = (
            (controller.downloadAsrModel, lambda: controller.asrDownloadProgress),
            (controller.downloadDiarizationModel, lambda: controller.diarizationDownloadProgress),
            (
                lambda: controller.downloadAudioModel(ai_models.SILERO_VAD_MODEL_ID),
                lambda: controller.audioModelProgress,
            ),
            (controller.installFfmpegRuntime, lambda: controller.ffmpegRuntimeProgress),
        )
        gui = threading.get_ident()
        emitted_on: list[int] = []
        # Direct: record the EMITTING thread (an auto connection would queue a
        # worker-thread emit to the GUI thread and hide it).
        controller.aiDownloadProgressChanged.connect(
            lambda: emitted_on.append(threading.get_ident()), Qt.ConnectionType.DirectConnection
        )
        for start, progress in ops:
            emitted_on.clear()
            runner.progress_first = True
            assert start() is True
            assert runner.worker_idents[-1] != gui  # the download really ran off-thread
            assert set(emitted_on) == {gui}
            assert 10 <= len(emitted_on) <= 105  # ≥ 1 % steps, not 500 ticks
            assert progress() == 1.0

            # Ticks still queued when the op finished are stale: dropped.
            emitted_on.clear()
            runner.progress_first = False
            assert start() is True
            assert progress() == 1.0
            assert emitted_on == [gui, gui]  # start + finish only


class _FakeModelLocation:
    def __init__(self, root: Path) -> None:
        from vienetts_app.core.model_manager import ManagedModelLocation

        self._inner = ManagedModelLocation(
            root=root,
            backbone_dir=root / "backbone",
            onnx_dir=root / "backbone" / "onnx_int8",
            codec_dir=root / "codec",
            format_version="official-v1",
            revision="rev",
        )

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


def _model_status(state="unavailable", progress=0.0, error="", location=None):
    from vienetts_app.core.model_manager import ModelStatus

    total = 10
    installed = total if state == "ready" else 0
    if state == "ready":
        progress = 1.0
    return ModelStatus(
        state=state,
        installed_bytes=installed,
        required_bytes=total,
        progress=progress,
        error=error,
        location=location,
    )


class _FakeModelManager:
    """Injectable ModelManager double: inspect/install without Hub or disk."""

    def __init__(self, status=None) -> None:
        from pathlib import Path as _Path

        self.root = _Path("/fake/models")
        self.status = status or _model_status()
        self.inspect_calls = 0
        self.install_calls = 0
        self.cancel_calls = 0
        self.queued: list = []
        self.seen_cancel = None

    def queue_statuses(self, *statuses) -> None:
        self.queued.extend(statuses)

    def inspect(self):
        self.inspect_calls += 1
        if self.queued:
            self.status = self.queued.pop(0)
        return self.status

    def install(self, cancelled=lambda: False, on_progress=lambda _s: None):
        self.install_calls += 1
        self.seen_cancel = cancelled
        for queued_status in list(self.queued):
            self.queued.remove(queued_status)
            self.status = queued_status
            on_progress(queued_status)
            if cancelled():
                break
        return self.status

    def install_offline_pack(self, source):
        self.install_calls += 1
        if self.queued:
            self.status = self.queued.pop(0)
        return self.status

    def cancel_staging(self) -> None:
        self.cancel_calls += 1


def _harness_with_model_manager(tmp_path: Path, manager: _FakeModelManager) -> Harness:
    harness = Harness(tmp_path)
    # Swap in the fake manager post-construction (construction must not scan).
    harness.controller._model_manager = manager  # noqa: SLF001
    harness.model_manager = manager  # type: ignore[attr-defined]
    return harness


class TestModelSetup:
    def test_download_model_updates_state_without_initializing_engine(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        manager = _FakeModelManager()
        manager.queue_statuses(
            _model_status("unavailable"),
            _model_status("downloading", progress=0.5),
            _model_status("ready", location=_FakeModelLocation(tmp_path)._inner),
        )
        harness = _harness_with_model_manager(tmp_path, manager)

        harness.controller.downloadOfficialModel()

        assert harness.controller.modelState == "ready"
        assert harness.controller.modelProgress == 1.0
        assert harness.engines == []

    def test_install_entry_points_shut_down_active_worker_before_install(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        manager = _FakeModelManager()
        manager.queue_statuses(
            _model_status("ready", location=_FakeModelLocation(tmp_path)._inner),
        )
        harness = _harness_with_model_manager(tmp_path, manager)
        harness.controller._ensure_worker()
        assert harness.controller._worker is not None
        harness.controller.downloadOfficialModel()
        assert harness.controller._worker is None

        manager = _FakeModelManager()
        manager.queue_statuses(
            _model_status("ready", location=_FakeModelLocation(tmp_path)._inner),
        )
        harness = _harness_with_model_manager(tmp_path, manager)
        harness.controller._ensure_worker()
        assert harness.controller._worker is not None
        harness.controller.importOfflinePack(str(tmp_path))
        assert harness.controller._worker is None

    def test_retry_refreshes_state_instead_of_dismissing_it(self, qcoreapp, tmp_path: Path) -> None:
        manager = _FakeModelManager(
            status=_model_status("unavailable", error="Network unavailable")
        )
        harness = _harness_with_model_manager(tmp_path, manager)

        harness.controller.refreshModelState()

        assert manager.inspect_calls == 1
        assert harness.controller.modelState == "unavailable"

    def test_custom_repo_refuses_download_with_explanation(self, qcoreapp, tmp_path: Path) -> None:
        harness = Harness(tmp_path)
        manager = _FakeModelManager()
        harness.controller._model_manager = manager  # noqa: SLF001
        harness.controller.modelRepo = "someone/custom"

        harness.controller.downloadOfficialModel()

        assert manager.install_calls == 0
        assert "advanced" in harness.controller.modelError.lower()

    def test_import_offline_pack_invalid_input_fails_without_crash(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        # Empty path: explain the expected pack layout instead of crashing.
        harness = Harness(tmp_path)
        manager = _FakeModelManager()
        harness.controller._model_manager = manager  # noqa: SLF001

        harness.controller.importOfflinePack("")

        assert "backbone" in harness.controller.modelError
        assert manager.install_calls == 0

        # Missing directory: fail with an error, no crash.
        harness = Harness(tmp_path)
        harness.controller.importOfflinePack("file://" + str(tmp_path / "no-pack"))

        assert harness.controller.modelState == "failed"
        assert harness.controller.modelError != ""

    def test_import_offline_pack_delegates_to_manager(self, qcoreapp, tmp_path: Path) -> None:
        harness = Harness(tmp_path)
        manager = _FakeModelManager()
        calls: list[Path] = []

        def fake_install_offline_pack(source: Path):
            calls.append(Path(source))
            return _model_status("ready")

        manager.install_offline_pack = fake_install_offline_pack  # type: ignore[attr-defined]
        harness.controller._model_manager = manager  # noqa: SLF001

        harness.controller.importOfflinePack(str(tmp_path / "pack"))

        assert [str(p) for p in calls] == [str(tmp_path / "pack")]
        assert harness.controller.modelState == "ready"


def _cuda_status(
    state: str = "unavailable",
    *,
    progress: float = 0.0,
    error: str = "",
    location: CudaRuntimeLocation | None = None,
) -> CudaRuntimeStatus:
    required = 20
    installed = required if state == "ready" else int(required * progress)
    return CudaRuntimeStatus(
        state=state,
        platform_key="linux-x64",
        installed_bytes=installed,
        required_bytes=required,
        progress=progress,
        error=error,
        location=location,
    )


def _cuda_location(tmp_path: Path) -> CudaRuntimeLocation:
    root = tmp_path / "runtime" / "cuda" / "cuda-cu128-v1"
    return CudaRuntimeLocation(
        root=root,
        site_packages=root / "site-packages",
        format_version="cuda-cu128-v1",
        platform_key="linux-x64",
        python_tag="cp313",
    )


class _FakeCudaManager:
    def __init__(self, status: CudaRuntimeStatus | None = None) -> None:
        self.status = status or _cuda_status()
        self.inspect_calls = 0
        self.install_calls = 0
        self.remove_calls: list[bool] = []
        self.progresses: list[CudaRuntimeStatus] = []
        self.cancelled = None

    def inspect(self) -> CudaRuntimeStatus:
        self.inspect_calls += 1
        return self.status

    def install(self, *, cancelled, on_progress) -> CudaRuntimeStatus:
        self.install_calls += 1
        self.cancelled = cancelled
        for status in self.progresses:
            on_progress(status)
        return self.status

    def remove(self, *, in_use: bool) -> CudaRuntimeStatus:
        self.remove_calls.append(in_use)
        if in_use:
            return _cuda_status("failed", error="runtime is in use; restart the app before removal")
        self.status = _cuda_status()
        return self.status


class _FakeCudaFactory:
    def __init__(self, manager: _FakeCudaManager | None) -> None:
        self.manager = manager
        self.roots: list[Path] = []

    def __call__(self, root: Path) -> _FakeCudaManager | None:
        self.roots.append(Path(root))
        return self.manager


class _DeferredBackground:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, Any, Any]] = []

    def __call__(self, work, done, _parent, *, on_error=None) -> None:
        self.calls.append((work, done, on_error))

    def complete(self, index: int = 0) -> None:
        work, done, _on_error = self.calls.pop(index)
        done(work())


class _WorkOnlyBackground:
    """Runs a queued work fn but never its done callback.

    Models the real startup window where the (fast) filesystem inspect has
    already published its result while the (slow) driver probe is still in
    flight inside the same background job.
    """

    def __init__(self) -> None:
        self.works: list[Any] = []

    def __call__(self, work, _done, _parent, *, on_error=None) -> None:
        self.works.append(work)

    def run_work(self, index: int = 0) -> Any:
        return self.works.pop(index)()


def _cuda_controller(
    tmp_path: Path,
    factory: _FakeCudaFactory,
    *,
    background=run_sync,
    discovery=lambda: [],
    driver_probe=lambda: CudaDriverProbe(available=True, cuda_version="12.8"),
    torch_probe=None,
) -> AppController:
    return AppController(
        data_dir=tmp_path,
        engine_factory=lambda **kwargs: FakeEngine(**kwargs),
        worker_factory=lambda engine: FakeWorker(engine),
        catalog=lambda: [],
        saved_names=lambda _voices: [],
        bg_runner=background,
        cuda_runtime_manager_factory=factory,
        local_cuda_discovery=discovery,
        cuda_driver_probe=driver_probe,
        torch_probe=torch_probe,
        audio_probe=lambda: True,
    )


def _qml_read(obj: Any, name: str) -> Any:
    """Read a property the way QML does — through the Qt meta-object.

    A direct Python attribute read never sees the bug these tests pin: Qt's
    ``int`` property type is 32-bit, so shiboken raises OverflowError inside
    the metacall for any byte count above 2 GiB.
    """
    meta = obj.metaObject()
    return meta.property(meta.indexOfProperty(name)).read(obj)


class TestQmlByteProperties:
    """Storage readouts reach QML as 64-bit values (Settings tab crash)."""

    def test_managed_cuda_storage_reads_multigigabyte_sizes(self, qcoreapp, tmp_path: Path) -> None:
        # Real linux-x64 manifest: required = 2 x 3,961,706,230 bytes.
        required = 7_923_412_460
        status = CudaRuntimeStatus(
            "downloading",
            platform_key="linux-x64",
            installed_bytes=1_073_741_824,
            required_bytes=required,
            progress=0.13,
        )
        controller = _cuda_controller(tmp_path, _FakeCudaFactory(_FakeCudaManager(status)))

        controller.refreshCudaRuntimeState()

        assert _qml_read(controller, "cudaRuntimeRequiredBytes") == required
        assert _qml_read(controller, "cudaRuntimeInstalledBytes") == 1_073_741_824

        # Model storage: same qlonglong surface for the model row.
        from vienetts_app.core.model_manager import ModelStatus

        required = 3_221_225_472
        manager = _FakeModelManager(
            ModelStatus(
                state="downloading",
                installed_bytes=2_147_483_648,
                required_bytes=required,
                progress=0.25,
            )
        )
        harness = _harness_with_model_manager(tmp_path, manager)

        harness.controller.refreshModelState()

        assert _qml_read(harness.controller, "modelRequiredBytes") == required
        assert _qml_read(harness.controller, "modelInstalledBytes") == 2_147_483_648


class TestCudaRuntimeSetup:
    def test_construction_neither_inspects_nor_downloads_or_discovers(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        manager = _FakeCudaManager()
        discovery_calls: list[bool] = []
        controller = _cuda_controller(
            tmp_path,
            _FakeCudaFactory(manager),
            discovery=lambda: discovery_calls.append(True) or [],
        )

        assert manager.inspect_calls == 0
        assert manager.install_calls == 0
        assert discovery_calls == []
        assert controller.cudaRuntimeState == "checking"
        assert controller.cudaRuntimeReady is False

    def test_unsupported_platform_exposes_no_install_action(self, qcoreapp, tmp_path: Path) -> None:
        controller = _cuda_controller(tmp_path, _FakeCudaFactory(None))

        controller.installCudaRuntime()
        controller.refreshCudaRuntimeState()

        assert controller.cudaRuntimeSupported is False
        assert controller.cudaRuntimeState == "unavailable"
        assert controller.cudaRuntimeError

        # Local discovery surfaces whatever the probe reports as opaque
        # diagnostic labels.
        controller = _cuda_controller(
            tmp_path,
            _FakeCudaFactory(_FakeCudaManager()),
            discovery=lambda: [
                LocalCudaRuntime("Local CUDA runtime 1", True, "compatible"),
                LocalCudaRuntime("Local CUDA runtime 2", False, "wrong version"),
            ],
        )
        controller.discoverLocalCudaRuntimes()
        assert controller.localCudaRuntimes == [
            {"label": "Local CUDA runtime 1", "compatible": True, "reason": "compatible"},
            {"label": "Local CUDA runtime 2", "compatible": False, "reason": "wrong version"},
        ]

    def test_driver_without_usable_cuda_disables_installation_but_keeps_diagnostics(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        location = _cuda_location(tmp_path)
        manager = _FakeCudaManager(_cuda_status("ready", progress=1.0, location=location))
        diagnostic_calls: list[bool] = []
        controller = _cuda_controller(
            tmp_path,
            _FakeCudaFactory(manager),
            discovery=lambda: diagnostic_calls.append(True) or [],
            driver_probe=lambda: CudaDriverProbe(available=False),
        )

        controller.refreshCudaRuntimeState()
        controller.installCudaRuntime()
        controller.discoverLocalCudaRuntimes()

        assert controller.cudaRuntimeDriverChecked is True
        assert controller.cudaRuntimeDriverReady is False
        assert controller.cudaRuntimeInstallAllowed is False
        assert manager.install_calls == 0
        assert diagnostic_calls == [True]
        controller.generate("cpu", "")
        assert controller._engine.init_kwargs["backend"] == "onnx"  # noqa: SLF001
        assert controller._engine.init_kwargs["cuda_runtime"] is None  # noqa: SLF001

    def test_install_defers_driver_probe_off_the_gui_thread(self, qcoreapp, tmp_path: Path) -> None:
        location = _cuda_location(tmp_path)
        manager = _FakeCudaManager(_cuda_status("ready", progress=1.0, location=location))
        background = _DeferredBackground()
        probe_calls: list[bool] = []

        def driver_probe() -> CudaDriverProbe:
            probe_calls.append(True)
            return CudaDriverProbe(available=True, cuda_version="12.8")

        controller = _cuda_controller(
            tmp_path,
            _FakeCudaFactory(manager),
            background=background,
            driver_probe=driver_probe,
        )

        controller.installCudaRuntime()

        assert probe_calls == []
        assert manager.install_calls == 0
        background.complete()  # driver probe lands off-thread; install starts
        assert probe_calls == [True]
        assert controller.cudaRuntimeDriverReady is True
        background.complete()  # install finishes
        assert manager.install_calls == 1
        assert controller.cudaRuntimeState == "ready"

    def test_auto_engine_defers_until_the_driver_probe_lands(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        # Startup race (slow nvidia-smi): the runtime inspect has landed but
        # the driver probe has not. The engine must receive "auto" plus the
        # tri-state gate instead of a premature ONNX resolution.
        location = _cuda_location(tmp_path)
        manager = _FakeCudaManager(_cuda_status("ready", progress=1.0, location=location))
        background = _WorkOnlyBackground()
        controller = _cuda_controller(tmp_path, _FakeCudaFactory(manager), background=background)

        controller.refreshCudaRuntimeState()
        background.run_work()  # inspect publishes; the driver probe is still pending

        assert controller.cudaRuntimeState == "ready"
        assert controller.cudaRuntimeDriverChecked is False
        assert controller.managed_cuda_engine_state() is None

        controller.generate("cuda", "")

        kwargs = controller._engine.init_kwargs
        assert kwargs["backend"] == "auto"
        assert kwargs["cuda_runtime"] == location
        assert callable(kwargs["cuda_driver_state"])
        assert kwargs["cuda_driver_state"]() is None  # still pending → engine waits

        controller._publish_cuda_runtime_driver_probe(
            CudaDriverProbe(available=True, cuda_version="12.8")
        )

        assert kwargs["cuda_driver_state"]() is True

    def test_managed_cuda_engine_state_is_tristate(self, qcoreapp, tmp_path: Path) -> None:
        location = _cuda_location(tmp_path)
        manager = _FakeCudaManager(_cuda_status("ready", progress=1.0, location=location))
        controller = _cuda_controller(tmp_path, _FakeCudaFactory(manager))

        assert controller.managed_cuda_engine_state() is None  # inspect not landed yet

        controller.refreshCudaRuntimeState()  # run_sync: inspect + driver probe land
        assert controller.managed_cuda_engine_state() is True

        controller._publish_cuda_runtime_driver_probe(CudaDriverProbe(available=False))
        assert controller.managed_cuda_engine_state() is False

    def test_driver_recheck_recovers_after_a_failed_probe(self, qcoreapp, tmp_path: Path) -> None:
        # A transient nvidia-smi failure must not be a dead end: the Settings
        # re-check button re-runs refreshCudaRuntimeState, which re-probes.
        location = _cuda_location(tmp_path)
        manager = _FakeCudaManager(_cuda_status("ready", progress=1.0, location=location))
        probes = [
            CudaDriverProbe(available=False),
            CudaDriverProbe(available=True, cuda_version="12.8"),
        ]
        controller = _cuda_controller(
            tmp_path, _FakeCudaFactory(manager), driver_probe=lambda: probes.pop(0)
        )

        controller.refreshCudaRuntimeState()
        assert controller.cudaRuntimeDriverChecked is True
        assert controller.cudaRuntimeDriverReady is False
        assert controller.cudaRuntimeInstallAllowed is False

        controller.refreshCudaRuntimeState()  # the re-check action
        assert controller.cudaRuntimeDriverReady is True
        assert controller.cudaRuntimeInstallAllowed is True

    def test_driver_version_is_published_before_the_changed_signal(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        # Slots re-resolving the engine readout run while cudaRuntimeDriverChanged
        # is emitted — they must already see the fresh version.
        location = _cuda_location(tmp_path)
        manager = _FakeCudaManager(_cuda_status("ready", progress=1.0, location=location))
        controller = _cuda_controller(tmp_path, _FakeCudaFactory(manager))
        seen: list[str | None] = []
        controller.cudaRuntimeDriverChanged.connect(
            lambda: seen.append(controller._cuda_runtime_driver_version)  # noqa: SLF001
        )

        controller._publish_cuda_runtime_driver_probe(  # noqa: SLF001
            CudaDriverProbe(available=True, cuda_version="12.6")
        )

        assert seen == ["12.6"]

    def test_install_is_explicit_and_publishes_progress(self, qcoreapp, tmp_path: Path) -> None:
        manager = _FakeCudaManager(
            _cuda_status("ready", progress=1.0, location=_cuda_location(tmp_path))
        )
        manager.progresses = [_cuda_status("downloading", progress=0.5)]
        controller = _cuda_controller(tmp_path, _FakeCudaFactory(manager))

        controller.installCudaRuntime()

        assert manager.install_calls == 1
        assert controller.cudaRuntimeProgress == pytest.approx(1.0)
        assert controller.cudaRuntimeInstalledBytes == 20
        assert controller.cudaRuntimeRequiredBytes == 20
        assert controller.cudaRuntimeReady is True

    def test_cancel_cuda_install_discards_stale_work_at_either_timing(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        # Cancel after the install started: the stale completion is discarded.
        manager = _FakeCudaManager(
            _cuda_status("ready", progress=1.0, location=_cuda_location(tmp_path))
        )
        background = _DeferredBackground()
        controller = _cuda_controller(tmp_path, _FakeCudaFactory(manager), background=background)

        controller.installCudaRuntime()
        background.complete()  # driver probe lands; install starts
        controller.cancelCudaRuntimeInstall()
        background.complete()  # stale install completion is discarded

        assert manager.cancelled is not None and manager.cancelled()
        assert controller.cudaRuntimeReady is False
        assert controller.cudaRuntimeState == "unavailable"

        # Cancel during the driver probe: the install never starts.
        manager = _FakeCudaManager(
            _cuda_status("ready", progress=1.0, location=_cuda_location(tmp_path))
        )
        background = _DeferredBackground()
        controller = _cuda_controller(tmp_path, _FakeCudaFactory(manager), background=background)

        controller.installCudaRuntime()
        controller.cancelCudaRuntimeInstall()
        background.complete()  # stale probe landing must not start the install

        assert manager.install_calls == 0
        assert controller.cudaRuntimeState == "unavailable"

    def test_remove_cuda_runtime_requires_restart_with_or_without_engine(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        # Removing a runtime loaded by a live engine explains the restart.
        location = _cuda_location(tmp_path)
        manager = _FakeCudaManager(_cuda_status("ready", progress=1.0, location=location))
        controller = _cuda_controller(tmp_path, _FakeCudaFactory(manager))
        controller.refreshCudaRuntimeState()
        controller.backend = "torch"

        controller.generate("hello", "")
        controller._engine._cuda_activation = object()  # noqa: SLF001 - loaded-runtime seam
        controller.removeCudaRuntime()

        assert manager.remove_calls == [True]
        assert "restart" in controller.cudaRuntimeError

        # The same removal after engine teardown still requires a restart.
        location = _cuda_location(tmp_path)
        manager = _FakeCudaManager(_cuda_status("ready", progress=1.0, location=location))
        controller = _cuda_controller(tmp_path, _FakeCudaFactory(manager))
        controller.refreshCudaRuntimeState()
        controller.backend = "torch"
        controller.generate("hello", "")
        controller._engine._cuda_activation = object()  # noqa: SLF001 - loaded-runtime seam

        controller.shutdown()
        controller.backend = "onnx"
        controller.removeCudaRuntime()

        assert controller._engine is None  # noqa: SLF001 - teardown dropped the engine
        assert manager.remove_calls == [True]
        assert "restart" in controller.cudaRuntimeError

        # While a removal is in flight, an install may not start.
        manager = _FakeCudaManager(
            _cuda_status("ready", progress=1.0, location=_cuda_location(tmp_path))
        )
        background = _DeferredBackground()
        controller = _cuda_controller(tmp_path, _FakeCudaFactory(manager), background=background)

        controller.removeCudaRuntime()
        controller.installCudaRuntime()

        assert len(background.calls) == 1
        assert manager.install_calls == 0
        background.complete()
        assert manager.remove_calls == [False]
        assert controller.cudaRuntimeState == "unavailable"

        # Nor may a refresh publish a stale ready state.
        manager = _FakeCudaManager(
            _cuda_status("ready", progress=1.0, location=_cuda_location(tmp_path))
        )
        background = _DeferredBackground()
        controller = _cuda_controller(tmp_path, _FakeCudaFactory(manager), background=background)

        controller.removeCudaRuntime()
        controller.refreshCudaRuntimeState()

        assert len(background.calls) == 1
        background.complete()
        assert manager.inspect_calls == 0
        assert controller.cudaRuntimeState == "unavailable"

    def test_ready_runtime_is_passed_only_to_a_torch_engine(self, qcoreapp, tmp_path: Path) -> None:
        location = _cuda_location(tmp_path)
        manager = _FakeCudaManager(_cuda_status("ready", progress=1.0, location=location))
        controller = _cuda_controller(tmp_path, _FakeCudaFactory(manager))
        controller.refreshCudaRuntimeState()

        controller.backend = "onnx"
        controller.generate("cpu", "")
        assert controller._engine.init_kwargs["cuda_runtime"] is None  # noqa: SLF001
        controller.shutdown()

        controller.backend = "torch"
        controller.generate("cuda", "")
        assert controller._engine.init_kwargs["cuda_runtime"] == location  # noqa: SLF001

    def test_auto_uses_ready_managed_runtime_only_with_usable_nvidia_driver(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        location = _cuda_location(tmp_path)
        manager = _FakeCudaManager(_cuda_status("ready", progress=1.0, location=location))
        controller = _cuda_controller(tmp_path, _FakeCudaFactory(manager))

        controller.refreshCudaRuntimeState()
        controller.generate("cuda", "")

        assert controller._engine.init_kwargs["backend"] == "torch"  # noqa: SLF001
        assert controller._engine.init_kwargs["cuda_runtime"] == location  # noqa: SLF001

        # Without a ready managed runtime "auto" stays on ONNX and passes no
        # managed runtime through.
        controller = _cuda_controller(tmp_path, _FakeCudaFactory(_FakeCudaManager()))
        controller.refreshCudaRuntimeState()
        controller.generate("cpu", "")
        assert controller._engine.init_kwargs["backend"] == "onnx"  # noqa: SLF001
        assert controller._engine.init_kwargs["cuda_runtime"] is None  # noqa: SLF001

    @pytest.mark.parametrize(
        ("driver_available", "expected_available", "expected_managed"),
        [(None, True, (True, "12.8")), (False, False, (False, None))],
        ids=["usable-driver", "unusable-driver"],
    )
    def test_torch_available_reflects_ready_managed_runtime_only_with_usable_driver(
        self,
        qcoreapp,
        tmp_path: Path,
        driver_available: bool | None,
        expected_available: bool,
        expected_managed: tuple[bool, Any],
    ) -> None:
        from vienetts_app.core.detector import TorchProbe

        location = _cuda_location(tmp_path)
        manager = _FakeCudaManager(_cuda_status("ready", progress=1.0, location=location))
        kwargs: dict[str, Any] = {"torch_probe": lambda: TorchProbe(installed=False)}
        if driver_available is not None:
            kwargs["driver_probe"] = lambda: CudaDriverProbe(available=driver_available)
        controller = _cuda_controller(tmp_path, _FakeCudaFactory(manager), **kwargs)

        controller.refreshCudaRuntimeState()

        assert controller.torchAvailable is expected_available
        assert controller.managed_cuda_for_detection() == expected_managed

    def test_a_cuda_flip_reprobes_torch_off_the_gui_thread(self, qcoreapp, tmp_path: Path) -> None:
        from vienetts_app.core.detector import TorchProbe

        answers = [TorchProbe(installed=False), TorchProbe(installed=True, cuda_available=True)]
        calls: list[int] = []

        def probe() -> TorchProbe:
            calls.append(1)
            return answers[len(calls) - 1]

        background = _DeferredBackground()
        controller = _cuda_controller(
            tmp_path, _FakeCudaFactory(_FakeCudaManager()), background=background, torch_probe=probe
        )
        assert controller.torchAvailable is False
        notified: list[bool] = []
        controller.torchAvailableChanged.connect(lambda: notified.append(controller.torchAvailable))

        controller._publish_cuda_runtime_status(  # noqa: SLF001
            _cuda_status("ready", progress=1.0, location=_cuda_location(tmp_path))
        )
        assert len(calls) == 1  # no probe inside the slot
        assert controller.torchAvailable is False  # previous answer kept meanwhile
        assert len(calls) == 1
        assert notified == []

        background.complete()
        assert len(calls) == 2
        assert notified == [True]
        assert controller.torchAvailable is True

        # A flip before any probe only notifies — nothing is cached to re-probe.
        background = _DeferredBackground()
        controller = _cuda_controller(
            tmp_path / "case-b", _FakeCudaFactory(_FakeCudaManager()), background=background
        )
        notified = []
        controller.torchAvailableChanged.connect(lambda: notified.append(1))

        controller._publish_cuda_runtime_driver_probe(  # noqa: SLF001
            CudaDriverProbe(available=True, cuda_version="12.8")
        )

        assert notified == [1]
        assert background.calls == []

        # Only the latest re-probe lands: a stale job that would answer True
        # is dropped by generation guard.
        from vienetts_app.core.detector import TorchProbe

        answers = iter(
            [TorchProbe(installed=True, cuda_available=True), TorchProbe(installed=False)]
        )
        background = _DeferredBackground()
        controller = _cuda_controller(
            tmp_path,
            _FakeCudaFactory(_FakeCudaManager()),
            background=background,
            torch_probe=lambda: next(answers),
        )
        controller._torch_available = False  # noqa: SLF001
        controller._publish_cuda_runtime_driver_probe(  # noqa: SLF001
            CudaDriverProbe(available=True, cuda_version="12.8")
        )
        controller._publish_cuda_runtime_driver_probe(CudaDriverProbe(available=False))  # noqa: SLF001
        notified = []
        controller.torchAvailableChanged.connect(lambda: notified.append(1))

        background.complete(0)  # stale generation: dropped
        assert notified == []
        assert controller._torch_available is False  # noqa: SLF001
        background.complete(0)
        assert controller.torchAvailable is False


def samples(count: int) -> int:
    return count


def completed(job_id: str, owner: str, sample_count: int) -> JobTerminal:
    fd, name = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    artifact = make_artifact(Path(name), job_id, sample_count)
    return JobTerminal(job_id=job_id, owner=owner, state="completed", value=artifact)  # type: ignore[arg-type]


def failed_terminal(job_id: str, owner: str, message: str) -> JobTerminal:
    return JobTerminal(job_id=job_id, owner=owner, state="failed", error=message)  # type: ignore[arg-type]


def cancelled_terminal(job_id: str, owner: str) -> JobTerminal:
    return JobTerminal(job_id=job_id, owner=owner, state="cancelled")  # type: ignore[arg-type]


class RecordingJobListener:
    """Audiobook-style listener: records tagged events by job ID."""

    def __init__(self) -> None:
        self.progress: list[Any] = []
        self.chunks: list[Any] = []
        self.terminals: list[JobTerminal] = []

    def on_synthesis_progress(self, event: Any) -> None:
        self.progress.append(event)

    def on_synthesis_chunk(self, event: Any) -> None:
        self.chunks.append(event)

    def on_synthesis_terminal(self, event: JobTerminal) -> None:
        self.terminals.append(event)


class TestJobIdentityRouting:
    """Phase 2 Task 3 RED: controller routes tagged events by job ID."""

    def test_foreground_identity_discards_stale_events_and_tracks_lifecycle(
        self, harness: Harness
    ) -> None:
        # A terminal for a superseded job never lands.
        harness.controller.generateStream("first", "")
        first = harness.worker.submitted[-1]
        harness.worker.terminal.emit(completed(first.id, "text", samples(4)))

        harness.controller.generateStream("second", "")
        second = harness.worker.submitted[-1]
        harness.worker.terminal.emit(completed(first.id, "text", samples(8)))

        assert harness.controller.foregroundJobId == second.id
        assert harness.controller.busy is True
        assert harness.controller.hasAudio is True

        # The foreground surfaces follow the live job's lifecycle.
        assert harness.controller.foregroundJobState == "queued"
        harness.worker.terminal.emit(completed(second.id, "text", samples(8)))
        assert harness.controller.foregroundJobState == "completed"
        assert harness.controller.busy is False

    def test_text_terminal_never_invokes_audiobook_listener(self, harness: Harness) -> None:
        listener = RecordingJobListener()
        listener_job_id = harness.controller.submit_stream_for_listener(
            "chapter", "", listener, kind="requested_chapter"
        )
        assert listener_job_id

        harness.controller.generate("text job", "")
        text_job = harness.worker.submitted[-1]
        harness.worker.terminal.emit(completed(text_job.id, "text", samples(4)))

        assert listener.terminals == []
        assert harness.controller.hasAudio is True

        # A listener submission is background work: it never claims the
        # foreground lane.
        job_id = harness.controller.submit_stream_for_listener("chapter text", "Adam", listener)
        assert job_id
        assert harness.controller.busy is False
        assert harness.controller.foregroundJobId == ""

    def test_terminalizing_one_audiobook_job_removes_only_its_listener(
        self, harness: Harness
    ) -> None:
        first_listener = RecordingJobListener()
        second_listener = RecordingJobListener()
        first_id = harness.controller.submit_stream_for_listener(
            "first", "", first_listener, kind="requested_chapter"
        )
        second_id = harness.controller.submit_stream_for_listener(
            "second", "", second_listener, kind="requested_chapter"
        )

        harness.worker.terminal.emit(completed(first_id, "audiobook", samples(4)))

        assert [t.job_id for t in first_listener.terminals] == [first_id]
        assert second_listener.terminals == []
        harness.worker.terminal.emit(completed(second_id, "audiobook", samples(4)))
        assert [t.job_id for t in second_listener.terminals] == [second_id]


class TestAudition:
    """Voice-preset pre-listen: sample lane streams without touching artifact state."""

    def test_audition_submits_flagged_job_without_busy(self, harness: Harness) -> None:
        harness.controller.auditionVoice("Minh Đức")
        (job,) = harness.worker.submitted
        assert job.audition is True
        # VieNeu's unset language is Vietnamese-first: the sample is Vietnamese.
        assert job.request.text == AUDITION_SAMPLE_TEXTS["vi"]
        assert job.request.voice == "Minh Đức"
        assert job.request.mode == "stream"
        assert job.live_transport is None  # silent: chunks never reach the speaker
        assert harness.controller.busy is False
        assert harness.controller.auditionVoiceId == "Minh Đức"
        assert harness.controller.auditionState == "loading"
        assert harness.controller.streamActive is False

        # Chunks keep the lane in loading without touching the live meter —
        # playback only starts once the sample is done.
        harness.worker.chunk_ready.emit(JobChunk(job.id, sample_count=16, peak=0.9))
        assert harness.controller.auditionState == "loading"
        assert harness.controller.streamActive is False
        assert harness.controller.streamLevel == pytest.approx(0.0)

    def test_audition_guards_blank_voice_and_busy(self, harness: Harness) -> None:
        harness.controller.auditionVoice("   ")
        assert harness.workers == []
        assert harness.controller.auditionState == "idle"

        # While a foreground job runs, auditioning is a no-op.
        harness.controller.generate("hi", "")
        harness.controller.auditionVoice("Minh Đức")
        assert len(harness.worker.submitted) == 1  # only the generate job
        assert harness.controller.auditionState == "idle"

    def test_audition_same_voice_toggles_off_and_new_voice_preempts(self, harness: Harness) -> None:
        harness.controller.auditionVoice("Minh Đức")
        first = harness.worker.submitted[-1]
        # Same voice → stop the active session.
        harness.controller.auditionVoice("Minh Đức")
        assert harness.worker.cancelled_job_ids == [first.id]
        assert harness.controller.auditionState == "idle"
        assert harness.controller.auditionVoiceId == ""
        # Different voice → cancel the active session and start the new one.
        harness.controller.auditionVoice("Minh Đức")
        active = harness.worker.submitted[-1]
        harness.controller.auditionVoice("Hà Vy")
        assert harness.worker.cancelled_job_ids == [first.id, active.id]
        second = harness.worker.submitted[-1]
        assert second.request.voice == "Hà Vy"
        assert harness.controller.auditionVoiceId == "Hà Vy"

    def test_audition_complete_caches_autoplays_without_artifact(
        self, harness: Harness, tmp_path: Path
    ) -> None:
        playback = FakeFilePlayback()
        harness.controller.attach_file_playback(playback)
        harness.controller.auditionVoice("Minh Đức")
        job = harness.worker.submitted[-1]
        assert harness.controller.hasArtifact is False
        harness.worker.complete_last(
            make_artifact(tmp_path / "aud.wav", job.id, 48_000), owner="text"
        )
        assert harness.controller.hasArtifact is False  # lane never commits
        assert harness.controller.busy is False
        assert harness.controller.auditionState == "playing"
        assert harness.controller.auditionVoiceId == "Minh Đức"
        assert len(playback.played) == 1
        cached = harness.controller._audition_cache_path("Minh Đức")  # noqa: SLF001
        assert cached.is_file()
        assert playback.played == [str(cached)]
        playback.finished.emit()
        assert harness.controller.auditionState == "idle"
        assert harness.controller.auditionVoiceId == ""

    def test_audition_cache_hit_plays_without_submit_and_preempt_stops_playback(
        self, harness: Harness
    ) -> None:
        cached = harness.controller._audition_cache_path("Minh Đức")  # noqa: SLF001
        write_wav_file(np.full(480, 0.25, dtype=np.float32), cached)
        playback = FakeFilePlayback()
        harness.controller.attach_file_playback(playback)
        harness.controller.auditionVoice("Minh Đức")
        assert harness.workers == []  # no synthesis needed
        assert harness.controller.auditionState == "playing"
        assert playback.played == [str(cached)]
        assert playback.sourcePath == str(cached)

        # Auditioning another voice halts the cached playback before the next
        # audition starts.
        harness.controller.auditionVoice("Hà Vy")
        assert playback.stops == 1
        assert harness.controller.auditionVoiceId == "Hà Vy"

    def test_audition_error_preempt_and_cancel_all_leave_the_lane_idle(
        self, harness: Harness
    ) -> None:
        # A worker error surfaces on errorText without a busy flip.
        harness.controller.auditionVoice("Minh Đức")
        harness.worker.fail_last("Voice 'X' not found")
        assert harness.controller.errorText == "Voice 'X' not found"
        assert harness.controller.busy is False
        assert harness.controller.auditionState == "idle"

        # A foreground generate cancels the audition lane.
        harness.controller.auditionVoice("Minh Đức")
        audition = harness.worker.submitted[-1]
        harness.controller.generate("hi", "")
        assert audition.id in harness.worker.cancelled_job_ids
        assert harness.controller.auditionState == "idle"
        assert harness.controller.busy is True
        harness.worker.fail_last("boom")

        # The cancel slot stops the audition session too.
        harness.controller.auditionVoice("Minh Đức")
        job = harness.worker.submitted[-1]
        harness.controller.cancel()
        assert job.id in harness.worker.cancelled_job_ids
        assert harness.controller.auditionState == "idle"

    def test_audition_cache_write_runs_off_the_gui_thread(
        self, harness: Harness, tmp_path: Path
    ) -> None:
        playback = FakeFilePlayback()
        harness.controller.attach_file_playback(playback)
        background = _DeferredBackground()
        harness.controller._run_bg = background  # noqa: SLF001
        harness.controller.auditionVoice("Minh Đức")
        job = harness.worker.submitted[-1]
        cached = harness.controller._audition_cache_path("Minh Đức")  # noqa: SLF001

        harness.worker.complete_last(make_artifact(tmp_path / "aud.wav", job.id, 48_000))
        assert not cached.exists()  # the copy is queued, not done in the slot
        assert harness.controller.auditionState == "loading"
        assert playback.played == []

        background.complete()
        assert cached.is_file()
        assert harness.controller.auditionState == "playing"
        assert playback.played == [str(cached)]

    def test_audition_stopped_while_caching_never_plays(
        self, harness: Harness, tmp_path: Path
    ) -> None:
        playback = FakeFilePlayback()
        harness.controller.attach_file_playback(playback)
        background = _DeferredBackground()
        harness.controller._run_bg = background  # noqa: SLF001
        harness.controller.auditionVoice("Minh Đức")
        job = harness.worker.submitted[-1]
        harness.worker.complete_last(make_artifact(tmp_path / "aud.wav", job.id, 48_000))

        harness.controller.stopAudition()
        background.complete()

        assert playback.played == []
        assert harness.controller.auditionState == "idle"

        # An invalid artifact fails in the slot: no cache copy is queued and
        # nothing plays. (A different voice — "Minh Đức" is now cached and
        # would not submit at all.)
        calls_before = len(background.calls)
        harness.controller.auditionVoice("Hà Vy")
        harness.worker.complete_last(make_artifact(tmp_path / "aud.wav", "f" * 32, 48_000))

        assert harness.controller.errorText == "Tệp âm thanh không hợp lệ."
        assert len(background.calls) == calls_before
        assert playback.played == []
        assert harness.controller.auditionState == "idle"


class TestWindowsFileLockResilience:
    """Windows file locking: retired artifacts and preview overwrites survive locks."""

    def test_release_retired_artifacts_shields_against_oserror(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vienetts_app.core.artifacts import SynthesisArtifact

        path = harness.tmp_path / "test_artifact.wav"
        artifact = SynthesisArtifact(
            job_id="job-1", path=path, sample_rate=48_000, samples=1, duration_ms=0
        )
        harness.controller._retired_artifacts.add(artifact)  # noqa: SLF001

        def fake_remove(self_store, target):
            raise PermissionError("[WinError 32] File locked")

        monkeypatch.setattr(
            harness.controller._artifact_store, "remove_if_unprotected", fake_remove
        )  # noqa: SLF001
        # Must not raise PermissionError and must retain artifact for next retry cycle
        harness.controller.release_retired_artifacts()
        assert artifact in harness.controller._retired_artifacts  # noqa: SLF001

    def test_worker_initialization_error_surfaces_without_crash(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # One node loops the three entry points (was parametrized).
        for entry_point, message in (
            ("generate", "ONNX DLL load failed [WinError 126]"),
            ("addVoice", "CUDA device assert failed"),
            ("auditionVoice", "Engine init error"),
        ):

            def failing_ensure(msg: str = message) -> None:
                raise RuntimeError(msg)

            monkeypatch.setattr(harness.controller, "_ensure_worker", failing_ensure)
            if entry_point == "generate":
                harness.controller.generate("hi", "Adam")
            elif entry_point == "addVoice":
                harness.controller.addVoice("TestVoice", "/path.wav", False)
            else:
                harness.controller.auditionVoice("Adam")
            assert harness.controller.busy is False
            assert message in harness.controller.errorText


class TestExportAudio:
    def _complete(self, harness: Harness, tmp_path: Path) -> None:
        harness.controller.generate("hi", "")
        job = harness.worker.submitted[-1]
        harness.worker.complete_last(make_artifact(tmp_path / "job.wav", job.id))

    def test_suffix_dispatch_mp3_wav_and_bare_names(self, harness: Harness, tmp_path: Path) -> None:
        self._complete(harness, tmp_path)
        mp3_target = tmp_path / "speech.mp3"
        assert harness.controller.exportAudio(str(mp3_target)) is True
        assert mp3_target.is_file()
        assert sf.info(str(mp3_target)).format == "MP3"
        assert harness.controller.lastExportPath == str(mp3_target)

        wav_target = tmp_path / "speech.wav"
        assert harness.controller.exportAudio(str(wav_target)) is True
        assert sf.info(str(wav_target)).subtype == "PCM_16"

        # Bare name defaults to wav.
        assert harness.controller.exportAudio(str(tmp_path / "clip")) is True
        assert (tmp_path / "clip.wav").is_file()

        # Bare name + exportFormat=mp3 completes with that format.
        harness.controller.exportFormat = "mp3"
        try:
            assert harness.controller.exportAudio(str(tmp_path / "clip_mp3")) is True
            assert (tmp_path / "clip_mp3.mp3").is_file()
        finally:
            harness.controller.exportFormat = "wav"

        # A reserved Windows device name is renamed, never written literally.
        assert harness.controller.exportAudio(str(tmp_path / "CON")) is True
        assert (tmp_path / "_CON.wav").is_file()
        # exists() sees the CON device itself on Windows; is_file() is the
        # check that no file was really written under the reserved name.
        assert not (tmp_path / "CON.wav").is_file()

        # An exportFormat the exporter cannot produce is rejected and reset.
        assert harness.controller.exportFormat == "wav"
        harness.controller.exportFormat = "ogg"
        assert harness.controller.exportFormat == "wav"
        assert harness.controller.errorText != ""

    def test_mp3_failure_reports_mp3_label(
        self, harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vienetts_app.core import audio

        self._complete(harness, tmp_path)

        def boom(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("full")

        monkeypatch.setattr(audio, "export_audio_file", boom)
        assert harness.controller.exportAudio(str(tmp_path / "out.mp3")) is True
        assert "Xuất MP3 thất bại" in harness.controller.errorText


# ── engine profiles (Phase 5 Task 5.1) ──────────────────────────────────────


def make_clone(clone_id: str, name: str, profile: str, transcript: str = "") -> CloneProfile:
    """One enrolled clone for the store fakes (never a real store on disk)."""
    return CloneProfile(
        clone_id=clone_id,
        name=name,
        profile=profile,  # type: ignore[arg-type] - the real store validates ids
        transcript=transcript,
        reference_path=Path("/fake") / f"{clone_id}.wav",
        content_hash="a" * 64,
        duration_seconds=3.0,
        sample_rate=24_000,
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )


def write_settings_file(tmp_path: Path, **values: Any) -> None:
    """Persist settings BEFORE a controller is built (migration tests)."""
    (tmp_path / "settings.json").write_text(json.dumps(values), encoding="utf-8")


def pin_official_format(tmp_path: Path) -> None:
    """Pin the official (PyTorch) model format for a harness built around it.

    The app's default Qwen format is GGUF (``models.Settings``), so a suite
    that wires the OFFICIAL installs — ``model_status``/``runtime_status``,
    ``qwen_ready``, the device vocabulary with ``mps`` — must state the format
    it means instead of riding the default and silently inspecting the other
    lane. Merges into whatever the test already pinned, so a test that wrote
    its own fields keeps them.
    """
    path = tmp_path / "settings.json"
    data: dict[str, Any] = {}
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("qwen_model_format", "official")
    write_settings_file(tmp_path, **data)


def qwen_model_location(tmp_path: Path, profile_key: str = "customvoice") -> Any:
    """A verified Qwen model install location under ``tmp_path``."""
    from vienetts_app.core.qwen_model_manager import QwenModelLocation

    root = tmp_path / "qwen" / "models" / profile_key
    return QwenModelLocation(
        root=root,
        profile_dir=root,
        shared_dir=tmp_path / "qwen" / "models" / "shared",
        format_version="1",
        profile_key=profile_key,
        revision="rev",
    )


def qwen_runtime_location(tmp_path: Path) -> Any:
    """A verified managed Qwen runtime location under ``tmp_path``."""
    from vienetts_app.core.qwen_runtime import QwenRuntimeLocation

    root = tmp_path / "qwen" / "runtime" / "linux-x64"
    return QwenRuntimeLocation(
        root=root,
        site_packages=root / "site-packages",
        format_version="1",
        platform_key="linux-x64",
        python_tag="cp313",
    )


class FakeQwenEngine:
    """The isolated-host engine object: records construction, never spawns."""

    engine_id = "pytorch"

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.profile = str(kwargs.get("profile", ""))
        self.closed = False
        self.initialized = False
        # The parent-side error seam: a real engine records the host's last
        # error frame (code + message) and the recovery path reads it back.
        self.error_code = ""
        self.error_message = ""

    @property
    def is_initialized(self) -> bool:
        return self.initialized

    def initialize(self) -> None:
        self.initialized = True

    def close(self) -> None:
        self.closed = True

    def last_error_code(self) -> str:
        return self.error_code

    def last_error_message(self) -> str:
        return self.error_message


class FakeQwenModelManager:
    """One Qwen profile's install manager: pinned status, no filesystem."""

    def __init__(
        self,
        root: Path,
        profile_key: str,
        *,
        status: QwenModelStatus | None = None,
        error: Exception | None = None,
        install_status: QwenModelStatus | None = None,
    ) -> None:
        self.root = Path(root)
        self.profile_key = profile_key
        self.status = status or QwenModelStatus(state="unavailable", profile_key=profile_key)
        self.error = error
        self.inspections = 0
        self.modes: list[str] = []
        # Lifecycle seam (Task 6.1): what install/repair/promote answer with.
        self.install_status = install_status or QwenModelStatus(
            state="ready", profile_key=profile_key, installed_bytes=4_000, required_bytes=4_000
        )
        self.calls: list[tuple[str, str]] = []
        self.offline_dirs: list[Path] = []
        self.progress: list[QwenModelStatus] = []

    def inspect(self, mode: str = "stamp") -> QwenModelStatus:
        self.inspections += 1
        self.modes.append(mode)
        if self.error is not None:
            raise self.error
        return self.status

    def _install_like(self, action: str, cancelled: Any, on_progress: Any) -> QwenModelStatus:
        self.calls.append((action, "cancelled" if cancelled() else "started"))
        on_progress(QwenModelStatus(state="downloading", installed_bytes=1_000))
        self.progress.append(QwenModelStatus(state="downloading", installed_bytes=1_000))
        self.status = self.install_status
        return self.status

    def install(self, cancelled: Any = lambda: False, on_progress: Any = None) -> QwenModelStatus:
        return self._install_like("install", cancelled, on_progress or (lambda _s: None))

    def repair(self, cancelled: Any = lambda: False, on_progress: Any = None) -> QwenModelStatus:
        return self._install_like("repair", cancelled, on_progress or (lambda _s: None))

    def install_offline_pack(
        self, pack_dir: Path, cancelled: Any = lambda: False, on_progress: Any = None
    ) -> QwenModelStatus:
        self.offline_dirs.append(Path(pack_dir))
        return self._install_like("offline", cancelled, on_progress or (lambda _s: None))

    def remove(self, *, in_use: bool = False, remove_shared: bool = False) -> QwenModelStatus:
        self.calls.append(("remove", f"in_use={in_use},shared={remove_shared}"))
        if in_use:
            self.status = QwenModelStatus(
                state="failed",
                profile_key=self.profile_key,
                error="model is in use; restart the app before removal",
            )
            return self.status
        self.status = QwenModelStatus(state="unavailable", profile_key=self.profile_key)
        return self.status


class FakeQwenGgufEngine(FakeQwenEngine):
    """The managed-native engine object: same record shape, GGUF engine id."""

    engine_id = "qwentts_cpp"


class FakeQwenGgufRuntimeManager:
    """The managed qwentts.cpp pack manager for one cell: pinned status."""

    def __init__(self, root: Path, cell: str, *, status: Any) -> None:
        self.root = Path(root)
        self.cell = cell
        self.status = status
        self.inspections = 0
        self.modes: list[str] = []
        self.calls: list[tuple[str, str]] = []
        self.offline_dirs: list[Path] = []

    def inspect(self, mode: str = "stamp") -> Any:
        self.inspections += 1
        self.modes.append(mode)
        return self.status

    def _install_like(self, action: str, cancelled: Any, on_progress: Any) -> Any:
        from vienetts_app.core.qwen_gguf_runtime import QwenGgufRuntimeStatus

        self.calls.append((action, "cancelled" if cancelled() else "started"))
        on_progress(QwenGgufRuntimeStatus(state="downloading", installed_bytes=500))
        self.status = QwenGgufRuntimeStatus(
            state="ready",
            cell=self.cell,
            installed_bytes=2_000,
            required_bytes=2_000,
            location=qwen_gguf_runtime_location(self.root.parent.parent, self.cell),
        )
        return self.status

    def install_online(self, cancelled: Any = lambda: False, on_progress: Any = None) -> Any:
        return self._install_like("install_online", cancelled, on_progress or (lambda _s: None))

    def repair(self, cancelled: Any = lambda: False, on_progress: Any = None, **_: Any) -> Any:
        return self._install_like("repair", cancelled, on_progress or (lambda _s: None))

    def install_from_offline_pack(
        self, pack_dir: Path, cancelled: Any = lambda: False, on_progress: Any = None
    ) -> Any:
        self.offline_dirs.append(Path(pack_dir))
        return self._install_like("offline", cancelled, on_progress or (lambda _s: None))

    def remove(self, *, in_use: bool = False) -> Any:
        from vienetts_app.core.qwen_gguf_runtime import QwenGgufRuntimeStatus

        self.calls.append(("remove", "in_use" if in_use else "free"))
        if in_use:
            self.status = QwenGgufRuntimeStatus(
                state="failed", error="runtime is in use; restart the app before removal"
            )
            return self.status
        self.status = QwenGgufRuntimeStatus(state="unavailable")
        return self.status

    def cancel_staging(self) -> None:
        self.calls.append(("cancel_staging", ""))


class FakeQwenGgufModelManager:
    """One variant's GGUF model install manager: pinned status."""

    def __init__(self, root: Path, variant: Any, *, status: Any) -> None:
        self.root = Path(root)
        self.variant = variant
        self.status = status
        self.inspections = 0
        self.modes: list[str] = []
        self.calls: list[tuple[str, str]] = []
        self.offline_dirs: list[Path] = []

    def inspect(self, mode: str = "stamp") -> Any:
        self.inspections += 1
        self.modes.append(mode)
        return self.status

    def _variant_key(self) -> str:
        key = {"qwen_base_0_6b": "base", "qwen_custom_0_6b": "customvoice"}
        return f"{key.get(self.variant.profile, self.variant.profile)}-{self.variant.quantization}"

    def _install_like(self, action: str, cancelled: Any, on_progress: Any) -> Any:
        from vienetts_app.core.qwen_gguf_models import QwenGgufModelStatus

        self.calls.append((action, "cancelled" if cancelled() else "started"))
        on_progress(QwenGgufModelStatus(state="downloading", installed_bytes=1_000))
        self.status = QwenGgufModelStatus(
            state="ready",
            installed_bytes=4_000,
            required_bytes=4_000,
            location=qwen_gguf_model_location(self.root.parent.parent, self._variant_key()),
        )
        return self.status

    def install(self, cancelled: Any = lambda: False, on_progress: Any = None) -> Any:
        return self._install_like("install", cancelled, on_progress or (lambda _s: None))

    def repair(self, cancelled: Any = lambda: False, on_progress: Any = None) -> Any:
        return self._install_like("repair", cancelled, on_progress or (lambda _s: None))

    def install_offline(
        self, source: Path, cancelled: Any = lambda: False, on_progress: Any = None
    ) -> Any:
        self.offline_dirs.append(Path(source))
        return self._install_like("install_offline", cancelled, on_progress or (lambda _s: None))

    def remove(self, *, in_use: bool = False, drop_shared: bool = False) -> Any:
        from vienetts_app.core.qwen_gguf_models import QwenGgufModelStatus

        self.calls.append(("remove", f"in_use={in_use},drop_shared={drop_shared}"))
        if in_use:
            self.status = QwenGgufModelStatus(
                state="failed",
                error="model is in use; restart the app before removal",
            )
            return self.status
        self.status = QwenGgufModelStatus(state="unavailable")
        return self.status

    def cancel_staging(self) -> None:
        self.calls.append(("cancel_staging", ""))


def qwen_gguf_runtime_location(tmp_path: Path, cell: str = "linux-x64-cpu") -> Any:
    """A verified qwentts.cpp pack location under ``tmp_path``."""
    from vienetts_app.core.qwen_gguf_runtime import QwenGgufRuntimeLocation

    root = tmp_path / "qwen" / "gguf-runtime" / cell / "1"
    return QwenGgufRuntimeLocation(
        root=root,
        library_path=root / "libqwen.so",
        format_version="1",
        cell=cell,
        device="cpu",
        abi_version=5,
        runtime_identity="test-pack",
        backends=("CPU",),
        dependencies=(),
        deployment_floor="",
    )


def qwen_gguf_model_location(tmp_path: Path, variant_key: str = "customvoice-Q8_0") -> Any:
    """A verified GGUF model pair location under ``tmp_path``."""
    from vienetts_app.core.qwen_gguf_models import QwenGgufModelLocation

    root = tmp_path / "qwen" / "gguf-models"
    return QwenGgufModelLocation(
        root=root / variant_key,
        talker_path=root / variant_key / "talker.gguf",
        tokenizer_path=root / "shared" / "codec.gguf",
        format_version="1",
        variant_key=variant_key,
        model_identity="test-model",
        revision="rev",
    )


class FakeQwenRuntimeManager:
    """The managed Qwen runtime manager: pinned status, no filesystem."""

    def __init__(
        self,
        root: Path,
        *,
        status: QwenRuntimeStatus | None = None,
        error: Exception | None = None,
        install_status: QwenRuntimeStatus | None = None,
    ) -> None:
        self.root = Path(root)
        self.status = status or QwenRuntimeStatus(state="unavailable")
        self.error = error
        self.inspections = 0
        self.install_status = install_status or QwenRuntimeStatus(
            state="ready", installed_bytes=2_000, required_bytes=2_000
        )
        self.calls: list[tuple[str, str]] = []
        self.offline_dirs: list[Path] = []
        self.progress: list[QwenRuntimeStatus] = []

    def inspect(self) -> QwenRuntimeStatus:
        self.inspections += 1
        if self.error is not None:
            raise self.error
        return self.status

    def _install_like(self, action: str, cancelled: Any, on_progress: Any) -> QwenRuntimeStatus:
        self.calls.append((action, "cancelled" if cancelled() else "started"))
        on_progress(QwenRuntimeStatus(state="downloading", installed_bytes=500))
        self.progress.append(QwenRuntimeStatus(state="downloading", installed_bytes=500))
        self.status = self.install_status
        return self.status

    def install(self, cancelled: Any = lambda: False, on_progress: Any = None) -> QwenRuntimeStatus:
        return self._install_like("install", cancelled, on_progress or (lambda _s: None))

    def repair(self, cancelled: Any = lambda: False, on_progress: Any = None) -> QwenRuntimeStatus:
        return self._install_like("repair", cancelled, on_progress or (lambda _s: None))

    def install_from_offline_pack(
        self, pack_dir: Path, cancelled: Any = lambda: False, on_progress: Any = None
    ) -> QwenRuntimeStatus:
        self.offline_dirs.append(Path(pack_dir))
        return self._install_like("offline", cancelled, on_progress or (lambda _s: None))

    def remove(self, *, in_use: bool = False) -> QwenRuntimeStatus:
        self.calls.append(("remove", "in_use" if in_use else "free"))
        if in_use:
            self.status = QwenRuntimeStatus(
                state="failed", error="runtime is in use; restart the app before removal"
            )
            return self.status
        self.status = QwenRuntimeStatus(state="unavailable")
        return self.status


class ProfileHarness:
    """AppController wired for engine-profile tests (Task 5.1).

    Every profile seam is injectable, so nothing here reaches the Hub, a Qwen
    manifest or real hardware: the Qwen managers answer with pinned statuses,
    the clone store answers with pinned clones, and the hardware probe answers
    with a pinned machine. ``deferred=True`` holds background results instead
    of running them inline, so a test can land a stale one late.
    """

    CPU = HardwareInfo(kind="none", torch_installed=False, cuda_version=None)

    def __init__(
        self,
        tmp_path: Path,
        *,
        model_status: QwenModelStatus | None = None,
        runtime_status: QwenRuntimeStatus | None = None,
        model_error: Exception | None = None,
        runtime_error: Exception | None = None,
        runtime_supported: bool = True,
        gguf_runtime_status: Any = None,
        gguf_model_status: Any = None,
        gguf_runtime_supported: bool = True,
        hardware: HardwareInfo | None = None,
        saved: list[str] | None = None,
        clones: tuple[CloneProfile, ...] = (),
        clone_store_error: Exception | None = None,
        deferred: bool = False,
        install_status: Any = None,
    ) -> None:
        self.tmp_path = tmp_path
        self.deferred = deferred
        self.install_status = install_status
        self.pending: list[tuple[Any, Any]] = []
        self.model_managers: list[FakeQwenModelManager] = []
        self.runtime_managers: list[FakeQwenRuntimeManager] = []
        self.clone_store_roots: list[Path] = []
        self.hardware_probes = 0
        self.hardware = hardware or self.CPU
        self.engines: list[FakeEngine] = []
        self.qwen_engines: list[FakeQwenEngine] = []
        self.qwen_gguf_engines: list[FakeQwenGgufEngine] = []
        self.gguf_runtime_managers: list[FakeQwenGgufRuntimeManager] = []
        self.gguf_model_managers: list[FakeQwenGgufModelManager] = []
        self.gguf_runtime_cells: list[str] = []
        self.workers: list[FakeWorker] = []
        self.providers: list[Any] = []
        self.order: list[str] = []
        self._saved = list(saved or [])
        self._clones = clones

        model_status = model_status or QwenModelStatus(state="unavailable")
        runtime_status = runtime_status or QwenRuntimeStatus(state="unavailable")
        from vienetts_app.core.qwen_gguf_models import QwenGgufModelStatus
        from vienetts_app.core.qwen_gguf_runtime import QwenGgufRuntimeStatus

        gguf_runtime_status = gguf_runtime_status or QwenGgufRuntimeStatus(state="unavailable")
        gguf_model_status = gguf_model_status or QwenGgufModelStatus(state="unavailable")
        model_managers: dict[str, FakeQwenModelManager] = {}
        gguf_model_managers: dict[Any, FakeQwenGgufModelManager] = {}
        gguf_runtime_managers: dict[str, FakeQwenGgufRuntimeManager] = {}

        def engine_factory(**kwargs: Any) -> FakeEngine:
            engine = FakeEngine(**kwargs)

            def close() -> None:
                self.order.append("engine_closed")
                engine.closed = True

            engine.close = close  # type: ignore[method-assign]
            self.engines.append(engine)
            return engine

        def qwen_engine_factory(**kwargs: Any) -> FakeQwenEngine:
            engine = FakeQwenEngine(**kwargs)
            self.qwen_engines.append(engine)
            return engine

        def worker_factory(engine: Any, providers: Any = None) -> FakeWorker:
            worker = FakeWorker(engine)

            def stop(timeout_ms: int = 5000) -> None:
                self.order.append("worker_stopped")
                FakeWorker.stop(worker, timeout_ms)

            worker.stop = stop  # type: ignore[method-assign]
            self.providers.append(providers)
            self.workers.append(worker)
            return worker

        def qwen_model_factory(root: Path, profile_key: str) -> FakeQwenModelManager:
            # One manager per profile, like the real factory does per key: an
            # install that lands stays visible to the next inspection.
            manager = model_managers.get(profile_key)
            if manager is None:
                manager = FakeQwenModelManager(
                    root,
                    profile_key,
                    status=model_status,
                    error=model_error,
                    install_status=self.install_status,
                )
                model_managers[profile_key] = manager
                self.model_managers.append(manager)
            return manager

        def qwen_runtime_factory(root: Path) -> FakeQwenRuntimeManager | None:
            if not runtime_supported:
                return None
            # Same idea: one runtime manager for the whole harness, so a repair
            # or removal is what the next inspection reports.
            if not self.runtime_managers:
                self.runtime_managers.append(
                    FakeQwenRuntimeManager(
                        root,
                        status=runtime_status,
                        error=runtime_error,
                        install_status=self.install_status,
                    )
                )
            return self.runtime_managers[0]

        def qwen_gguf_runtime_factory(root: Path, cell: str) -> FakeQwenGgufRuntimeManager | None:
            self.gguf_runtime_cells.append(cell)
            if not gguf_runtime_supported:
                return None
            manager = gguf_runtime_managers.get(cell)
            if manager is None:
                manager = FakeQwenGgufRuntimeManager(root, cell, status=gguf_runtime_status)
                gguf_runtime_managers[cell] = manager
                self.gguf_runtime_managers.append(manager)
            return manager

        def qwen_gguf_model_factory(root: Path, variant: Any) -> FakeQwenGgufModelManager:
            manager = gguf_model_managers.get(variant)
            if manager is None:
                manager = FakeQwenGgufModelManager(root, variant, status=gguf_model_status)
                gguf_model_managers[variant] = manager
                self.gguf_model_managers.append(manager)
            return manager

        def qwen_gguf_engine_factory(**kwargs: Any) -> FakeQwenGgufEngine:
            engine = FakeQwenGgufEngine(**kwargs)
            self.qwen_gguf_engines.append(engine)
            return engine

        def clone_store_factory(root: Path) -> Any:
            self.clone_store_roots.append(Path(root))
            if clone_store_error is not None:
                raise clone_store_error
            enrolled = self._clones

            class Store:
                def list(self, profile: str | None = None) -> tuple[CloneProfile, ...]:
                    return tuple(
                        clone for clone in enrolled if profile is None or clone.profile == profile
                    )

                def prompt_for(self, clone_id: str) -> ClonePrompt:
                    for clone in enrolled:
                        if clone.clone_id == clone_id:
                            return ClonePrompt(
                                reference_path=str(clone.reference_path),
                                transcript=clone.transcript,
                            )
                    raise KeyError(clone_id)

            return Store()

        def hardware_probe() -> HardwareInfo:
            self.hardware_probes += 1
            return self.hardware

        def bg_runner(work, on_done, parent, *, on_error=None) -> None:
            if deferred:
                self.pending.append((work, on_done))
            else:
                run_sync(work, on_done, parent, on_error=on_error)

        self.controller = AppController(
            data_dir=tmp_path,
            engine_factory=engine_factory,
            worker_factory=worker_factory,
            catalog=fake_catalog,
            saved_names=lambda _voices_dir: list(self._saved),
            bg_runner=bg_runner,
            audio_probe=lambda: True,
            qwen_model_manager_factory=qwen_model_factory,
            qwen_runtime_manager_factory=qwen_runtime_factory,
            clone_store_factory=clone_store_factory,
            hardware_probe=hardware_probe,
            qwen_engine_factory=qwen_engine_factory,
            qwen_gguf_runtime_manager_factory=qwen_gguf_runtime_factory,
            qwen_gguf_model_manager_factory=qwen_gguf_model_factory,
            qwen_gguf_engine_factory=qwen_gguf_engine_factory,
        )

    @classmethod
    def qwen_ready(cls, tmp_path: Path, **kwargs: Any) -> "ProfileHarness":
        """A harness whose Qwen model, runtime and device are all resolved.

        The defaults are only the seams a submission needs to reach a worker:
        pinned ready locations and a CUDA-capable machine. Any keyword the
        constructor takes still overrides them.

        The OFFICIAL format is pinned: this helper wires the PyTorch install
        (``model_status``/``runtime_status``), so it must not depend on the
        app's GGUF default.
        """
        pin_official_format(tmp_path)
        kwargs.setdefault(
            "model_status",
            QwenModelStatus(state="ready", location=qwen_model_location(tmp_path)),
        )
        kwargs.setdefault(
            "runtime_status",
            QwenRuntimeStatus(state="ready", location=qwen_runtime_location(tmp_path)),
        )
        kwargs.setdefault(
            "hardware", HardwareInfo(kind="nvidia", torch_installed=True, cuda_version="12.4")
        )
        return cls(tmp_path, **kwargs)

    @classmethod
    def qwen_gguf_ready(cls, tmp_path: Path, **kwargs: Any) -> "ProfileHarness":
        """A harness whose managed qwentts.cpp runtime and GGUF models are ready.

        The pinned locations claim verification — no digest checks run — and
        the defaults answer for the cpu cell. Any keyword still overrides.
        """
        from vienetts_app.core.qwen_gguf_models import QwenGgufModelStatus
        from vienetts_app.core.qwen_gguf_runtime import QwenGgufRuntimeStatus

        kwargs.setdefault(
            "gguf_runtime_status",
            QwenGgufRuntimeStatus(state="ready", location=qwen_gguf_runtime_location(tmp_path)),
        )
        kwargs.setdefault(
            "gguf_model_status",
            QwenGgufModelStatus(state="ready", location=qwen_gguf_model_location(tmp_path)),
        )
        return cls(tmp_path, **kwargs)

    @property
    def worker(self) -> FakeWorker:
        return self.workers[-1]

    @property
    def engine(self) -> FakeEngine:
        return self.engines[-1]

    def run_pending(self, index: int = -1) -> None:
        """Land one held background result (work + delivery) on this thread."""
        work, on_done = self.pending.pop(index)
        on_done(work())

    def manager_for(self, profile_key: str) -> FakeQwenModelManager:
        """The (single) fake model manager for one Qwen profile."""
        return next(
            manager for manager in self.model_managers if manager.profile_key == profile_key
        )

    @property
    def runtime_manager(self) -> FakeQwenRuntimeManager:
        return self.runtime_managers[0]

    def read_settings(self) -> dict[str, Any]:
        """Saved settings, or ``{}`` when the controller has not saved yet."""
        path = self.tmp_path / "settings.json"
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture()
def profiles(qcoreapp, tmp_path: Path) -> ProfileHarness:
    # These suites exercise the official (PyTorch) install surface; pin the
    # format so they never silently ride the app's GGUF default.
    pin_official_format(tmp_path)
    return ProfileHarness(tmp_path)


class TestEngineProfiles:
    """Task 5.1: profile state, catalogs, device truth, guarded switching."""

    # ── initial state and settings migration ────────────────────────────────

    def test_active_profile_comes_from_settings_and_unknown_migrates(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        write_settings_file(tmp_path, engine_profile=QWEN_BASE, temperature=1.2)
        controller = ProfileHarness(tmp_path).controller
        assert controller.engineProfile == QWEN_BASE
        assert controller.engineProfileLabel == "Qwen3-TTS Base 0.6B"
        # A Qwen profile's runtime is inspected (never assumed ready)…
        assert controller.profileRuntimeState == "checking"
        assert controller.profileReady is False
        # …and the rest of the settings file survives the profile read.
        assert controller.temperature == pytest.approx(1.2)

        # An unknown persisted profile migrates to VieNeu without losing the
        # rest of the settings file.
        write_settings_file(
            tmp_path, engine_profile="qwen_9b_future", temperature=0.9, theme="dark"
        )
        controller = ProfileHarness(tmp_path).controller
        assert controller.engineProfile == VIENEU
        assert controller.temperature == pytest.approx(0.9)
        assert controller.theme == "dark"

    def test_construction_inspects_nothing_and_probes_no_hardware(
        self, profiles: ProfileHarness
    ) -> None:
        # NFR-3.1: startup stays model-free and disk-free — the Qwen managers
        # and the hardware probe are only reached by refreshProfileState().
        assert profiles.model_managers == []
        assert profiles.runtime_managers == []
        assert profiles.clone_store_roots == []
        assert profiles.hardware_probes == 0
        assert profiles.controller.engineDevice == "checking"

    # ── capability surface ─────────────────────────────────────────────────

    def test_languages_and_voices_follow_the_active_profile(self, profiles: ProfileHarness) -> None:
        controller = profiles.controller
        assert [item["code"] for item in controller.profileLanguages] == ["vi", "en"]
        assert controller.profileVoices == []  # VieNeu's voices are its catalog
        assert controller.voices != []  # the legacy (VieNeu-shaped) catalog stays
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        languages = controller.profileLanguages
        assert languages[0] == {
            "code": "auto",
            "label": "Auto",
            "modelName": "Auto",
            "isAuto": True,
        }
        assert len(languages) == 11
        assert "vi" not in [item["code"] for item in languages]
        voices = controller.profileVoices
        assert len(voices) == 9
        assert voices[0]["id"] == "Vivian"
        assert voices[0]["nativeLanguage"] == "Chinese"
        assert voices[0]["description"]  # speaker notes survive for the picker

    def test_profile_clones_are_engine_scoped(self, qcoreapp, tmp_path: Path) -> None:
        harness = ProfileHarness(
            tmp_path,
            saved=["Giọng cũ"],
            clones=(
                make_clone("c1", "Base clone", QWEN_BASE, transcript="xin chào"),
                make_clone("c2", "Custom clone", QWEN_CUSTOM),
            ),
        )
        controller = harness.controller
        # VieNeu reads its own SDK registry, never the store.
        assert [clone["id"] for clone in controller.profileClones] == ["Giọng cũ"]
        assert harness.clone_store_roots == []
        assert controller.switchEngineProfile(QWEN_BASE) is True
        assert [clone["id"] for clone in controller.profileClones] == ["c1"]
        assert controller.profileClones[0]["transcript"] == "xin chào"
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        assert [clone["id"] for clone in controller.profileClones] == ["c2"]

    def test_clone_store_lazy_rebuilt_per_profile_and_broken_degrades_empty(
        self, profiles: ProfileHarness, tmp_path: Path
    ) -> None:
        controller = profiles.controller
        assert controller.switchEngineProfile(QWEN_BASE) is True
        assert len(profiles.clone_store_roots) == 0  # switching alone opens nothing
        assert controller.profileClones == []
        assert controller.profileClones == []
        assert len(profiles.clone_store_roots) == 1  # built once, then reused
        assert profiles.clone_store_roots[0] == profiles.tmp_path  # the data dir
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        assert controller.profileClones == []
        assert len(profiles.clone_store_roots) == 2  # a switch drops the old store

        # A broken store degrades to an empty catalog and retries every read
        # instead of caching the failure.
        harness = ProfileHarness(tmp_path, clone_store_error=OSError("no disk"))
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_BASE) is True
        assert controller.profileClones == []
        assert controller.profileClones == []
        assert len(harness.clone_store_roots) == 2

    # ── device resolution ──────────────────────────────────────────────────

    def test_device_is_resolved_off_thread_after_refresh(self, profiles: ProfileHarness) -> None:
        controller = profiles.controller
        assert controller.engineDevice == "checking"
        controller.refreshProfileState()
        assert profiles.hardware_probes == 1
        assert controller.engineDevice == "cpu"
        assert controller.profileRuntimeReady is True

    def test_switch_resolves_the_new_profiles_device(self, qcoreapp, tmp_path: Path) -> None:
        write_settings_file(tmp_path, qwen_model_format="official", qwen_device="cuda")
        controller = ProfileHarness(tmp_path).controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        assert controller.engineDevice == "cuda"  # an explicit device is honored

    def test_default_qwen_factories_target_the_app_data_dir(self, qcoreapp, tmp_path: Path) -> None:
        from vienetts_app.ui.controller import (
            _default_clone_store,
            _default_qwen_model_manager,
            _default_qwen_runtime_manager,
        )

        manager = _default_qwen_model_manager(tmp_path, "customvoice")
        assert manager.root == tmp_path / "qwen" / "models"
        assert manager.profile_key == "customvoice"
        assert _default_clone_store(tmp_path).root == tmp_path / "clones"
        runtime = _default_qwen_runtime_manager(tmp_path)
        assert runtime is None or runtime.root == tmp_path / "qwen" / "runtime"

    @pytest.mark.parametrize(
        ("profile", "qwen_device", "hardware", "expected"),
        [
            (VIENEU, "auto", HardwareInfo("nvidia", True, "12.4"), "cuda"),
            (VIENEU, "cuda", HardwareInfo("nvidia", False, None), "cpu"),
            (VIENEU, "auto", HardwareInfo("none", False, None), "cpu"),
            (QWEN_BASE, "cuda", HardwareInfo("none", False, None), "cuda"),
            (QWEN_BASE, "cpu", HardwareInfo("nvidia", True, "12.4"), "cpu"),
            (QWEN_BASE, "auto", HardwareInfo("nvidia", True, "12.4"), "cuda"),
            (QWEN_BASE, "auto", HardwareInfo("apple_silicon", False, None), "mps"),
            (QWEN_BASE, "auto", HardwareInfo("none", False, None), "cpu"),
        ],
    )
    def test_resolve_profile_device_truth_table(
        self, profile: str, qwen_device: str, hardware: HardwareInfo, expected: str
    ) -> None:
        assert resolve_profile_device(profile, hardware, qwen_device) == expected  # type: ignore[arg-type]

    # ── switching: refusals ────────────────────────────────────────────────

    def test_switch_noop_and_refused_inputs(self, profiles: ProfileHarness) -> None:
        controller = profiles.controller
        # Switching to the already-active profile is a silent no-op.
        assert controller.switchEngineProfile(VIENEU) is True
        assert controller.errorText == ""
        # Unknown and empty keys are refused with an error.
        assert controller.switchEngineProfile("qwen_9b") is False
        assert "qwen_9b" in controller.errorText
        assert controller.engineProfile == VIENEU
        assert controller.switchEngineProfile("") is False
        assert "(trống)" in controller.errorText

    def test_switch_gate_busy_queued_work_and_duck_typed_probe(
        self, profiles: ProfileHarness
    ) -> None:
        controller = profiles.controller
        # A running foreground job refuses the switch…
        controller.generate("xin chào", "")
        assert controller.busy is True
        assert controller.switchEngineProfile(QWEN_CUSTOM) is False
        assert "Không thể đổi engine" in controller.errorText
        assert controller.engineProfile == VIENEU
        assert profiles.worker.stopped is False
        # …and once the job settles but the worker reports queued work, the
        # gate still refuses.
        profiles.worker.fail_last("boom")
        assert controller.busy is False
        profiles.worker.pending_work = True
        assert controller.switchEngineProfile(QWEN_CUSTOM) is False
        assert controller.engineProfile == VIENEU
        # Clearing the queue allows it again; the probe is duck-typed, so a
        # worker double without has_pending_work doesn't block the gate either.
        profiles.worker.pending_work = False
        profiles.worker.has_pending_work = None  # type: ignore[method-assign]
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True

    # ── switching: teardown, persistence, state ────────────────────────────

    def test_switch_shuts_the_owner_down_before_activating(self, profiles: ProfileHarness) -> None:
        controller = profiles.controller
        controller.generate("xin chào", "")
        profiles.worker.fail_last("boom")
        engine, worker = profiles.engine, profiles.worker
        seen: list[str] = []
        controller.engineProfileChanged.connect(lambda: seen.append("activated"))
        languages: list[str] = []
        controller.synthesisLanguageChanged.connect(
            lambda: languages.append(controller.synthesisLanguage)
        )
        emitted: list[str] = []
        for name in (
            "engineProfileChanged",
            "engineProfilesChanged",
            "profileCatalogChanged",
            "voicesChanged",
            "engineDeviceChanged",
        ):
            getattr(controller, name).connect(lambda n=name: emitted.append(n))
        assert controller.switchEngineProfile(QWEN_BASE) is True
        assert profiles.order == ["worker_stopped", "engine_closed"]
        assert seen == ["activated"]
        assert worker.stopped is True and engine.closed is True
        assert controller.engineProfile == QWEN_BASE
        assert controller._worker is None and controller._engine is None  # noqa: SLF001
        # The switch persists and announces itself across the profile surface.
        assert profiles.read_settings()["engine_profile"] == QWEN_BASE
        assert set(emitted) >= {
            "engineProfileChanged",
            "engineProfilesChanged",
            "profileCatalogChanged",
            "voicesChanged",
        }
        assert [entry["isActive"] for entry in controller.engineProfiles] == [
            False,
            False,
            False,
            True,
        ]
        # The stored code survives the switch (""), but the EFFECTIVE language
        # changes (VieNeu's unset default → Qwen's "auto"): consumers binding
        # the property must be told even when the stored value did not move.
        assert languages == ["auto"]

    def test_switch_applies_even_when_the_settings_write_fails(
        self, profiles: ProfileHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import vienetts_app.ui.controller as controller_module

        def boom(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("read-only home")

        monkeypatch.setattr(controller_module, "save_settings", boom)
        controller = profiles.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        assert controller.engineProfile == QWEN_CUSTOM
        assert "Không thể lưu cài đặt" in controller.errorText

    # ── switching: readiness ───────────────────────────────────────────────

    def test_profile_readiness_seeded_and_resolved_across_switches(
        self, profiles: ProfileHarness, qcoreapp, tmp_path: Path
    ) -> None:
        controller = profiles.controller
        assert controller.switchEngineProfile(QWEN_BASE) is True
        # No Qwen install exists in this data dir, so its profile is not ready…
        assert controller.profileModelReady is False
        assert controller.profileRuntimeReady is False
        assert controller.switchEngineProfile(VIENEU) is True
        assert controller.profileRuntimeReady is True
        # …and the official install status is engine-independent: it is mirrored,
        # never re-inspected (that inspect re-hashes every model file).
        assert controller.profileModelState == controller.modelState

        # A Qwen switch resolves model and runtime readiness off the pinned
        # managers and reports the resolved device.
        pin_official_format(tmp_path)  # this suite wires the official install
        harness = ProfileHarness(
            tmp_path,
            model_status=QwenModelStatus(
                state="ready", installed_bytes=3_000, required_bytes=3_000, progress=1.0
            ),
            runtime_status=QwenRuntimeStatus(
                state="ready", installed_bytes=2_000, required_bytes=2_000, progress=1.0
            ),
            hardware=HardwareInfo("nvidia", True, "12.4"),
        )
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        assert controller.profileModelState == "ready"
        assert controller.profileModelReady is True
        assert controller.profileModelInstalledBytes == 3_000
        assert controller.profileModelRequiredBytes == 3_000
        assert controller.profileRuntimeState == "ready"
        assert controller.profileRuntimeError == ""
        assert controller.profileReady is True
        assert controller.engineDevice == "cuda"
        assert "customvoice" in [m.profile_key for m in harness.model_managers]
        assert harness.model_managers[-1].root == tmp_path  # the app data dir
        assert harness.runtime_managers[-1].root == tmp_path

    def test_qwen_load_failure_reports_state_and_error(self, qcoreapp, tmp_path: Path) -> None:
        pin_official_format(tmp_path)  # this suite wires the official install
        harness = ProfileHarness(
            tmp_path,
            model_error=RuntimeError("install metadata is corrupt"),
            runtime_error=RuntimeError("runtime is incomplete"),
        )
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_BASE) is True
        assert controller.profileModelState == "failed"
        assert controller.profileModelReady is False
        assert controller.profileModelError == "install metadata is corrupt"
        assert controller.profileRuntimeState == "failed"
        assert controller.profileRuntimeError == "runtime is incomplete"
        assert controller.profileReady is False

        # A Qwen profile on a platform with no managed runtime cell reports
        # "unsupported" and never builds a runtime manager. (The first harness
        # persisted QWEN_BASE above, so this one must leave it first.)
        harness = ProfileHarness(tmp_path, runtime_supported=False)
        controller = harness.controller
        assert controller.switchEngineProfile(VIENEU) is True
        assert controller.switchEngineProfile(QWEN_BASE) is True
        assert controller.profileRuntimeState == "unsupported"
        assert controller.profileRuntimeReady is False
        assert harness.runtime_managers == []

    def test_stale_profile_result_is_dropped(self, qcoreapp, tmp_path: Path) -> None:
        pin_official_format(tmp_path)  # this suite wires the official install
        harness = ProfileHarness(
            tmp_path,
            model_status=QwenModelStatus(state="ready", installed_bytes=3_000),
            deferred=True,
        )
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        assert len(harness.pending) == 1
        assert controller.switchEngineProfile(QWEN_BASE) is True
        assert len(harness.pending) == 2
        harness.run_pending(0)  # the CustomVoice result lands after the switch
        assert controller.engineProfile == QWEN_BASE
        assert controller.profileModelState == "checking"
        assert controller.engineDevice == "checking"
        harness.run_pending(0)
        assert controller.profileModelState == "ready"

    def test_prewarm_on_uninstalled_qwen_profile_is_silent(self, qcoreapp, tmp_path: Path) -> None:
        # The warmup runs on a post-paint timer at every launch: a refused
        # engine build (model ready, runtime not installed) is an expected
        # state, not a fatal error — the first real submission surfaces the
        # actionable reason.
        write_settings_file(tmp_path, engine_profile=QWEN_CUSTOM)
        harness = ProfileHarness(
            tmp_path,
            model_status=QwenModelStatus(state="ready", location=qwen_model_location(tmp_path)),
            runtime_status=QwenRuntimeStatus(state="unavailable"),
        )
        harness.controller.prewarm_engine()  # must not raise
        assert harness.qwen_engines == []
        assert harness.workers == []
        assert harness.controller.errorText == ""
        assert harness.controller.busy is False

    def test_refresh_profile_state_reports_only_change(
        self, profiles: ProfileHarness, tmp_path: Path
    ) -> None:
        controller = profiles.controller
        emissions: list[str] = []
        controller.profileModelChanged.connect(lambda: emissions.append("model"))
        controller.profileRuntimeChanged.connect(lambda: emissions.append("runtime"))
        controller.profileReadyChanged.connect(lambda: emissions.append("ready"))
        controller.engineDeviceChanged.connect(lambda: emissions.append("device"))
        controller.refreshProfileState()
        # VieNeu: the runtime is ready by construction and the model status is
        # still the initial "checking", so only the device actually changes.
        assert emissions == ["device"]
        controller.refreshProfileState()
        assert emissions == ["device"]  # unchanged values emit nothing

        # A Qwen profile that already published both axes on the switch emits
        # nothing on re-refresh either.
        harness = ProfileHarness(
            tmp_path,
            model_status=QwenModelStatus(state="ready", installed_bytes=10),
            runtime_status=QwenRuntimeStatus(state="ready", installed_bytes=5),
        )
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_BASE) is True
        emissions = []
        controller.profileModelChanged.connect(lambda: emissions.append("model"))
        controller.profileRuntimeChanged.connect(lambda: emissions.append("runtime"))
        controller.profileReadyChanged.connect(lambda: emissions.append("ready"))
        controller.refreshProfileState()
        # Nothing changed since the switch published both axes, so a re-refresh
        # is silent — the UI is not asked to rebind unchanged readiness.
        assert emissions == []

    # ── switching: notifications, teardown budget, retired engines ─────────

    def test_switch_does_not_drain_the_thread_pool(
        self, profiles: ProfileHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A mid-switch pool drain stalls the GUI behind unrelated work (a
        # GB-scale download) for seconds; in-flight results are already
        # generation-guarded, so internal teardowns never wait on the pool.
        import vienetts_app.ui.controller as controller_module

        drains: list[bool] = []
        monkeypatch.setattr(
            controller_module, "drain_thread_pool", lambda *a, **k: drains.append(True)
        )
        assert profiles.controller.switchEngineProfile(QWEN_CUSTOM) is True
        assert drains == []
        profiles.controller.shutdown()  # the quit path still drains
        assert drains == [True]

    def test_switch_uses_a_short_worker_stop_budget(self, profiles: ProfileHarness) -> None:
        controller = profiles.controller
        controller.generate("hi", "")
        profiles.worker.fail_last("boom")
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        # A warmup mid-load cannot be interrupted: the switch retries on the
        # retire timer instead of freezing the GUI for the full quit budget.
        assert profiles.worker.stop_budgets == [500]

    def test_quit_shutdown_keeps_the_full_worker_budget(self, harness: Harness) -> None:
        harness.controller.generate("hi", "")
        harness.controller.shutdown()
        assert harness.worker.stop_budgets == [5000]

    def test_retired_worker_is_retried_until_the_thread_exits(
        self, profiles: ProfileHarness
    ) -> None:
        # A warmup in flight cannot be interrupted, so the pair is retired —
        # and a timer finishes the close. Previously the retry only ran inside
        # the next shutdown(), leaving a still-loading host resident for the
        # rest of the session after a mid-warmup switch.
        controller = profiles.controller
        controller.generate("hi", "")
        profiles.worker.fail_last("boom")
        profiles.worker.isRunning = lambda: True  # stuck mid-load
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        engine = profiles.engines[0]
        assert engine.closed is False
        assert controller._retired_workers == [(profiles.worker, engine)]  # noqa: SLF001
        assert controller._retire_timer.isActive()  # noqa: SLF001

        profiles.worker.isRunning = lambda: False  # the load finished
        controller._retire_timer.timeout.emit()  # noqa: SLF001 - one tick
        assert engine.closed is True
        assert controller._retired_workers == []  # noqa: SLF001
        assert controller._retire_timer.isActive() is False  # noqa: SLF001
        # The retry polls with a zero budget — a timer tick must never block.
        assert 0 in profiles.worker.stop_budgets


# ── Qwen settings management (Phase 6 Task 6.1) ─────────────────────────────


@pytest.fixture()
def x64_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend this process runs on an x64 host the pinned runtime covers.

    The release matrix only pins Windows/Linux x64 and Apple Silicon, and CI
    may run anywhere, so the device tests pin the host instead of asserting the
    machine they happen to run on.
    """
    from vienetts_app.core import qwen_runtime_manifest

    monkeypatch.setattr(qwen_runtime_manifest, "host_platform_tag", lambda: "linux_x86_64")


@pytest.fixture()
def arm_mac_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend this process runs on an Apple Silicon Mac."""
    from vienetts_app.core import qwen_runtime_manifest

    monkeypatch.setattr(qwen_runtime_manifest, "host_platform_tag", lambda: "macosx_11_0_arm64")


class TestQwenDeviceSettings:
    """Task 6.1: the compute-device choice is platform truth, not preference."""

    def test_default_device_is_auto_and_reports_the_resolved_value(
        self, profiles: ProfileHarness, x64_host: None
    ) -> None:
        controller = profiles.controller
        assert controller.qwenDevice == "auto"
        # Nothing is resolved before the post-paint inspection.
        options = {option["value"]: option for option in controller.qwenDeviceOptions}
        assert options["auto"]["resolved"] == ""
        assert controller.qwenCpuGuidance == ""  # no guess before it lands
        controller.refreshProfileState()
        options = {option["value"]: option for option in controller.qwenDeviceOptions}
        assert options["auto"]["resolved"] == "cpu"  # the pinned CPU machine
        assert options["auto"]["active"] is True
        assert options["auto"]["supported"] is True
        # The machine is CPU-only, so the CPU warning shows before a download.
        assert "CPU" in controller.qwenCpuGuidance
        # Linux x64 pins CPU + CUDA wheels, but this machine has no NVIDIA GPU.
        assert options["cpu"]["supported"] is True
        assert options["cpu"]["reason"] == ""
        assert options["cuda"]["supported"] is False
        assert "NVIDIA" in options["cuda"]["reason"]
        # MPS has no wheels for this platform at all.
        assert options["mps"]["supported"] is False
        assert "không có runtime Qwen" in options["mps"]["reason"]

    def test_auto_device_inspects_the_runtime_variant_it_resolved(
        self, qcoreapp, tmp_path: Path, x64_host: None
    ) -> None:
        """The first pass must inspect the variant its OWN device resolution picked.

        With the default ``qwen_device=auto`` the controller has no pinned
        platform key until an inspection publishes one. A pass that built its
        manager from that still-empty field resolved nothing and reported
        ``unsupported`` — an installable machine read as a platform without a
        runtime, so the profile never became ready and every synthesis action
        stayed blocked with "install the Qwen runtime in Settings" even after a
        successful install. No factory is injected here: this is the production
        wiring (the real pinned managers against an empty data dir).
        """
        write_settings_file(tmp_path, engine_profile=QWEN_CUSTOM, qwen_device="auto")
        controller = AppController(
            data_dir=tmp_path,
            bg_runner=run_sync,
            audio_probe=lambda: True,
            hardware_probe=lambda: HardwareInfo(
                kind="none", torch_installed=False, cuda_version=None
            ),
        )
        controller.refreshProfileState()
        from vienetts_app.core import qwen_gguf_runtime_manifest as gguf_manifest

        assert controller.qwenRuntimePlatformKey == gguf_manifest.host_cell_key("cpu")
        # Installable, simply not installed in this data dir.
        assert controller.profileRuntimeState == "unavailable"
        assert controller.profileRuntimeError == ""
        assert controller.profileReady is False

    def test_apple_silicon_device_options_and_mps_variant(
        self, qcoreapp, tmp_path: Path, arm_mac_host: None
    ) -> None:
        pin_official_format(tmp_path)  # this suite wires the official install
        # An Intel-behaving Mac offers CPU only; MPS needs Apple Silicon
        # hardware and CUDA has no macOS wheels at all.
        harness = ProfileHarness(tmp_path)
        controller = harness.controller
        controller.refreshProfileState()
        options = {option["value"]: option for option in controller.qwenDeviceOptions}
        assert options["cpu"]["supported"] is True
        assert options["mps"]["supported"] is False
        assert "Apple Silicon" in options["mps"]["reason"]
        assert options["cuda"]["supported"] is False

        # On Apple Silicon hardware MPS is offered, auto-resolves to it, and
        # pinning it selects the MPS runtime variant.
        harness = ProfileHarness(tmp_path, hardware=HardwareInfo("apple_silicon", True, None))
        controller = harness.controller
        controller.refreshProfileState()
        options = {option["value"]: option for option in controller.qwenDeviceOptions}
        assert options["mps"]["supported"] is True
        assert options["auto"]["resolved"] == "mps"
        assert controller.setQwenDevice("mps") is True
        assert controller.qwenRuntimePlatformKey == "macos-arm64-mps"
        assert controller.qwenRuntimeVariantLabel == "macOS arm64 · MPS"
        assert controller.qwenCpuGuidance == ""  # MPS is not the slow path

    def test_an_unsupported_platform_reports_no_runtime(
        self, profiles: ProfileHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vienetts_app.core import qwen_runtime_manifest

        monkeypatch.setattr(qwen_runtime_manifest, "host_platform_tag", lambda: None)
        controller = profiles.controller
        assert controller.qwenRuntimeSupported is False
        assert controller.qwenRuntimeState == "unsupported"
        assert controller.qwenRuntimePlatformKey == ""
        assert controller.qwenRuntimeVariantLabel == ""
        assert controller.qwenRuntimeRequiredBytes == 0
        # Every concrete device explains why it cannot be used on this host.
        options = {option["value"]: option for option in controller.qwenDeviceOptions}
        for value in ("cpu", "cuda", "mps"):
            assert options[value]["supported"] is False
            assert options[value]["reason"]

        # A host without a runtime cell also refuses install and import —
        # no manager is ever built.
        pin_official_format(tmp_path)  # this suite wires the official install
        harness = ProfileHarness(tmp_path, runtime_supported=False)
        controller = harness.controller
        controller.refreshQwenState()
        assert controller.qwenRuntimeState == "unsupported"
        assert controller.qwenRuntimeReady is False
        controller.installQwenRuntime()
        assert "không có runtime Qwen" in controller.errorText
        controller.importQwenRuntimePack(str(tmp_path))
        assert "không có runtime Qwen" in controller.errorText
        assert controller.qwenRuntimeBusy is False
        assert harness.runtime_managers == []

    def test_device_choice_persists_and_announces(
        self, profiles: ProfileHarness, x64_host: None
    ) -> None:
        controller = profiles.controller
        seen: list[str] = []
        controller.qwenDeviceChanged.connect(lambda: seen.append(controller.qwenDevice))
        assert controller.setQwenDevice("cuda") is True
        assert controller.qwenDevice == "cuda"
        assert seen == ["cuda"]
        assert profiles.read_settings()["qwen_device"] == "cuda"
        # An explicit choice pins the runtime variant immediately.
        assert controller.qwenRuntimePlatformKey == "linux-x64-cuda"
        assert controller.qwenRuntimeVariantLabel == "Linux x64 · CUDA"
        # The CPU warning follows the device that will actually run.
        assert controller.qwenCpuGuidance == ""
        # Idempotent writes are accepted without a second notification.
        assert controller.setQwenDevice("cuda") is True
        assert seen == ["cuda"]

    def test_device_choice_retires_the_idle_engine(self, qcoreapp, tmp_path: Path) -> None:
        harness = ProfileHarness.qwen_ready(tmp_path)
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        controller.generate("你好", "Vivian")
        harness.worker.complete_last(
            make_artifact(tmp_path / "q.wav", harness.worker.submitted[-1].id)
        )
        engine = harness.qwen_engines[0]
        assert controller.setQwenDevice("cpu") is True
        # The host was built under the old device: it is retired on the spot,
        # so the next submission's stamped device is the one that runs.
        assert engine.closed is True
        controller.generate("你好", "Vivian")
        stamped = harness.worker.submitted[-1].request.context
        assert stamped.resolved_device == "cpu"
        assert harness.qwen_engines[-1].kwargs["device"] == "cpu"

    def test_device_choice_refused_while_busy_and_invalid_values(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        harness = ProfileHarness.qwen_ready(tmp_path)
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        controller.generate("你好", "Vivian")
        assert controller.busy is True
        assert controller.setQwenDevice("cpu") is False
        assert controller.qwenDevice == "auto"
        assert "khi đang xử lý" in controller.errorText
        assert harness.qwen_engines[0].closed is False

        # An invalid device is refused without persisting.
        fresh = ProfileHarness(tmp_path)
        assert fresh.controller.setQwenDevice("tpu") is False
        assert "Thiết bị Qwen không hợp lệ" in fresh.controller.errorText
        assert fresh.controller.qwenDevice == "auto"
        assert fresh.read_settings()["qwen_device"] == "auto"  # the refusal wrote nothing

    def test_a_device_change_is_refused_while_an_install_runs_but_not_a_probe(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        pin_official_format(tmp_path)  # this suite wires the official install
        harness = ProfileHarness(tmp_path, deferred=True)
        controller = harness.controller
        controller.refreshQwenState()
        harness.run_pending(0)  # land the inspection first
        controller.installQwenModel("base")  # now an install owns the lane
        assert controller.qwenRuntimeBusy is True
        assert controller.setQwenDevice("cpu") is False
        assert "Đang cài đặt Qwen" in controller.errorText
        assert controller.qwenDevice == "auto"

        # A read-only inspection is superseded, not a blocker: refusing with
        # "installing" while only a probe was in flight was a stale gate —
        # every profile switch opens exactly this window.
        harness = ProfileHarness(tmp_path, deferred=True)
        controller = harness.controller
        controller.refreshQwenState()
        assert controller.qwenRuntimeBusy is True  # inspection in flight
        assert controller.setQwenDevice("cpu") is True
        assert controller.qwenDevice == "cpu"
        # The change re-dispatched a fresh inspection for the new device.
        assert len(harness.pending) == 2


class TestQwenRuntimeManagement:
    """Task 6.1: install / import / cancel / repair / remove through Settings."""

    def test_install_downloads_verifies_and_reports_storage(
        self, profiles: ProfileHarness, x64_host: None
    ) -> None:
        controller = profiles.controller
        controller.setQwenDevice("cpu")  # pin the variant
        assert controller.qwenRuntimeState == "unavailable"
        assert controller.qwenRuntimeRequiredBytes > 0  # from the pinned manifest
        assert controller.qwenRuntimeStoragePath == str(profiles.tmp_path / "qwen" / "runtime")

        assert controller.installQwenRuntime() is None
        manager = profiles.runtime_manager
        assert manager.calls == [("install", "started")]
        assert manager.progress  # progress was reported through the lane
        assert controller.qwenRuntimeState == "ready"
        assert controller.qwenRuntimeReady is True
        assert controller.qwenRuntimeInstalledBytes == 2_000
        # The denominator is the pinned payload, not the status's disk-space
        # preflight (twice the payload): a finished 410 MB download must not
        # read "Downloaded 410 MB of 820 MB" (VieNeuTTSApp-rn5).
        assert (
            controller.qwenRuntimeRequiredBytes
            == qwen_runtime_manifest.manifest_bytes_for_platform("linux-x64-cpu")
        )
        assert controller.qwenRuntimeBusy is False

    def test_a_retry_reports_the_bytes_already_verified_on_disk(
        self, qcoreapp, tmp_path: Path, x64_host: None
    ) -> None:
        pin_official_format(tmp_path)  # this suite wires the official install
        """A resumed install must not show an empty bar next to its bytes.

        The card pairs the progress bar with "downloaded N of M", so the
        start-state publish has to carry the ratio of the bytes already on
        disk. It published 0.0 with the full payload verified — the screenshot
        in VieNeuTTSApp-rn5: "Downloaded 410 MB of 820 MB" and an empty bar.
        """
        payload = qwen_runtime_manifest.manifest_bytes_for_platform("linux-x64-cpu")
        harness = ProfileHarness(
            tmp_path,
            runtime_status=QwenRuntimeStatus(
                state="failed", installed_bytes=payload, required_bytes=payload * 2
            ),
            deferred=True,
        )
        controller = harness.controller
        controller.setQwenDevice("cpu")
        harness.run_pending(0)
        assert controller.qwenRuntimeState == "failed"
        assert controller.qwenRuntimeRequiredBytes == payload  # not the 2x preflight

        controller.installQwenRuntime()
        assert controller.qwenRuntimeState == "downloading"
        assert controller.qwenRuntimeInstalledBytes == payload
        assert controller.qwenRuntimeProgress == 1.0  # every byte is on disk

    def test_cancel_drops_the_in_flight_install(
        self, qcoreapp, tmp_path: Path, x64_host: None
    ) -> None:
        harness = ProfileHarness(tmp_path, deferred=True)
        controller = harness.controller
        controller.setQwenDevice("cpu")
        harness.run_pending(0)  # land the inspection the switch queued
        assert controller.qwenRuntimeBusy is False
        controller.installQwenRuntime()
        assert controller.qwenRuntimeState == "downloading"
        assert controller.qwenRuntimeBusy is True
        controller.cancelQwenRuntimeInstall()
        assert controller.qwenRuntimeState == "unavailable"
        assert controller._qwen_operation == "cancelling"  # noqa: SLF001 - lane held until exit
        assert controller.qwenRuntimeBusy is True
        # The held install result is stale now: landing it drops the result and unlocks the lane.
        harness.run_pending(0)
        assert controller.qwenRuntimeState == "unavailable"
        assert controller.qwenRuntimeBusy is False
        assert controller._qwen_operation is None  # noqa: SLF001

    def test_repair_remove_and_import_dispatch_to_the_manager(
        self, qcoreapp, tmp_path: Path, x64_host: None
    ) -> None:
        pin_official_format(tmp_path)  # this suite wires the official install
        harness = ProfileHarness(
            tmp_path,
            runtime_error=RuntimeError("install metadata is corrupt"),
            install_status=QwenRuntimeStatus(state="ready", installed_bytes=2_000),
        )
        controller = harness.controller
        controller.setQwenDevice("cpu")
        assert controller.qwenRuntimeState == "failed"
        assert controller.qwenRuntimeError == "install metadata is corrupt"
        manager = harness.runtime_manager
        manager.error = None  # the repair succeeds where the inspect failed
        controller.repairQwenRuntime()
        assert manager.calls == [("repair", "started")]
        assert controller.qwenRuntimeState == "ready"
        assert controller.qwenRuntimeError == ""

        # Remove refuses while an engine holds the runtime.
        case = tmp_path / "case-b"
        case.mkdir()
        harness = ProfileHarness.qwen_ready(case)
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        controller.generate("你好", "Vivian")
        assert harness.qwen_engines
        controller.removeQwenRuntime()
        assert harness.runtime_manager.calls == [("remove", "in_use")]
        assert controller.qwenRuntimeState == "failed"
        assert "in use" in controller.qwenRuntimeError

        # With no engine holding it, the same action deletes an idle runtime.
        case = tmp_path / "case-c"
        case.mkdir()
        pin_official_format(case)
        harness = ProfileHarness(
            case,
            runtime_status=QwenRuntimeStatus(state="ready", installed_bytes=2_000),
        )
        controller = harness.controller
        controller.setQwenDevice("cpu")
        assert controller.qwenRuntimeState == "ready"
        controller.removeQwenRuntime()
        assert harness.runtime_manager.calls == [("remove", "free")]
        assert controller.qwenRuntimeState == "unavailable"

        # An offline pack import delegates to the manager; an empty selection
        # is a refusal with an actionable reason, not a crash.
        case = tmp_path / "case-d"
        case.mkdir()
        pin_official_format(case)
        harness = ProfileHarness(case)
        controller = harness.controller
        controller.setQwenDevice("cpu")
        controller.importQwenRuntimePack("")
        assert "Chọn thư mục" in controller.qwenRuntimeError
        pack = tmp_path / "qwen-runtime-pack"
        pack.mkdir()
        controller.importQwenRuntimePack(str(pack))
        assert harness.runtime_manager.offline_dirs == [pack]
        assert controller.qwenRuntimeState == "ready"


class TestRuntimeRecovery:
    """A host failure caused by the runtime lands on the card that can fix it.

    The job banner only carries text; the runtime card is where the user can
    act (Repair), and the profile view is what disables synthesis with "open
    Settings". Both are driven by the host's error CODE, never by the message.
    """

    MESSAGE = (
        "the managed Qwen runtime is incomplete: Python module 'sox' is missing. "
        "Repair the managed Qwen runtime in Settings and try again."
    )

    def test_a_runtime_incomplete_failure_flips_the_runtime_card(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        harness = ProfileHarness.qwen_ready(tmp_path)
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        controller.generate("你好", "Vivian")
        (engine,) = harness.qwen_engines
        engine.error_code = RUNTIME_INCOMPLETE_CODE
        engine.error_message = self.MESSAGE

        harness.worker.fail_last(self.MESSAGE)

        assert controller.qwenRuntimeState == "failed"
        assert controller.qwenRuntimeError == self.MESSAGE
        assert controller.profileRuntimeState == "failed"
        assert controller.profileRuntimeError == self.MESSAGE
        assert controller.profileReady is False

    def test_a_model_failure_leaves_the_runtime_card_alone(self, qcoreapp, tmp_path: Path) -> None:
        """Only an incomplete runtime is fixed from Settings — a bad model is not."""
        harness = ProfileHarness.qwen_ready(tmp_path)
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        controller.generate("你好", "Vivian")
        (engine,) = harness.qwen_engines
        engine.error_code = "load_failed"
        engine.error_message = "model directory is missing"

        harness.worker.fail_last("model directory is missing")

        assert controller.qwenRuntimeState == "ready"  # untouched
        assert controller.qwenRuntimeError == ""
        assert controller.profileReady is True

        # A VieNeu job failure is not blamed on the runtime card either.
        assert controller.switchEngineProfile(VIENEU) is True
        controller.generate("xin chào", "Minh Đức")
        harness.worker.fail_last("Tệp âm thanh không hợp lệ.")
        assert controller.qwenRuntimeState != "failed"
        assert controller.qwenRuntimeError == ""


class TestQwenModelManagement:
    """Task 6.1: both pinned checkpoints, their shared files, per-row actions."""

    def test_rows_list_both_checkpoints_before_anything_is_installed(
        self, profiles: ProfileHarness
    ) -> None:
        controller = profiles.controller
        controller.refreshQwenState()
        rows = {row["key"]: row for row in controller.qwenModels}
        assert set(rows) == {"customvoice", "base"}
        assert rows["customvoice"]["label"] == "Qwen3-TTS CustomVoice 0.6B"
        assert rows["base"]["label"] == "Qwen3-TTS Base 0.6B"
        assert rows["customvoice"]["state"] == "unavailable"
        assert rows["customvoice"]["ready"] is False
        assert rows["customvoice"]["isActive"] is False  # VieNeu is active
        # Storage is stated before the download: pinned size + shared content.
        assert rows["base"]["installedBytes"] == 0
        assert rows["base"]["requiredBytes"] > 0
        assert controller.qwenSharedBytes > 0
        assert controller.qwenSharedBytes < rows["base"]["requiredBytes"]
        assert controller.qwenModelStoragePath == str(profiles.tmp_path / "qwen" / "models")

    def test_the_active_profiles_row_marks_itself_and_feeds_readiness(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        pin_official_format(tmp_path)  # this suite wires the official install
        harness = ProfileHarness(
            tmp_path,
            model_status=QwenModelStatus(state="ready", installed_bytes=4_000),
            runtime_status=QwenRuntimeStatus(state="ready", installed_bytes=2_000),
            hardware=HardwareInfo("nvidia", True, "12.4"),
        )
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_BASE) is True
        rows = {row["key"]: row for row in controller.qwenModels}
        assert rows["base"]["isActive"] is True
        assert rows["customvoice"]["isActive"] is False
        assert controller.profileModelState == "ready"

    def test_install_a_single_checkpoint_and_refuse_an_unknown_key(
        self, profiles: ProfileHarness
    ) -> None:
        controller = profiles.controller
        # An unknown profile key is refused before a manager is ever built.
        controller.installQwenModel("qwen_1_7b")
        assert "Hồ sơ Qwen không hợp lệ" in controller.errorText
        assert profiles.model_managers == []

        controller.refreshQwenState()
        controller.installQwenModel("base")
        rows = {row["key"]: row for row in controller.qwenModels}
        assert rows["base"]["state"] == "ready"
        assert rows["base"]["installedBytes"] == 4_000
        assert rows["customvoice"]["state"] == "unavailable"  # untouched
        assert rows["customvoice"]["busy"] is False
        assert controller.qwenModelBusy is False
        assert profiles.manager_for("base").calls == [("install", "started")]
        assert profiles.manager_for("customvoice").calls == []

    def test_progress_ticks_do_not_republish_the_row_model(self, profiles: ProfileHarness) -> None:
        # Every progress tick used to emit qwenModelsChanged — a fresh list
        # rebuilt every Repeater delegate per callback for the whole
        # download. State changes still publish immediately; progress-only
        # updates coalesce to a few Hz.
        controller = profiles.controller
        emits: list[int] = []
        controller.qwenModelsChanged.connect(lambda: emits.append(1))
        generation = controller._qwen_generation  # noqa: SLF001
        for done in (100, 200, 300, 400):
            controller._on_qwen_status_signal(  # noqa: SLF001
                (
                    generation,
                    "model",
                    "base",
                    QwenModelStatus(
                        state="downloading",
                        installed_bytes=done,
                        required_bytes=4000,
                        progress=done / 4000,
                    ),
                )
            )
        assert len(emits) == 1  # only the first tick (busy + state change)
        # …while the rows always carry the freshest data regardless.
        rows = {row["key"]: row for row in controller.qwenModels}
        assert rows["base"]["installedBytes"] == 400
        # Once the emit window expires the next progress tick publishes again.
        controller._qwen_models_emit_after = 0.0  # noqa: SLF001
        controller._on_qwen_status_signal(  # noqa: SLF001
            (
                generation,
                "model",
                "base",
                QwenModelStatus(
                    state="downloading",
                    installed_bytes=500,
                    required_bytes=4000,
                    progress=0.125,
                ),
            )
        )
        assert len(emits) == 2

        # …while a state transition is never coalesced: each one publishes.
        before = len(emits)
        controller._on_qwen_status_signal(  # noqa: SLF001
            (generation, "model", "base", QwenModelStatus(state="ready", progress=1.0))
        )
        controller._on_qwen_status_signal(  # noqa: SLF001
            (
                generation,
                "model",
                "base",
                QwenModelStatus(state="failed", error="checksum mismatch"),
            )
        )
        assert len(emits) == before + 2

    def test_cancel_only_affects_the_busy_row(self, qcoreapp, tmp_path: Path) -> None:
        pin_official_format(tmp_path)  # this suite wires the official install
        harness = ProfileHarness(tmp_path, deferred=True)
        controller = harness.controller
        controller.refreshQwenState()
        harness.run_pending(0)
        controller.installQwenModel("customvoice")
        assert controller.qwenModelBusy is True
        rows = {row["key"]: row for row in controller.qwenModels}
        assert rows["customvoice"]["busy"] is True
        assert rows["base"]["busy"] is False
        controller.cancelQwenModelDownload("base")  # not the busy row: no-op
        assert controller.qwenModelBusy is True
        controller.cancelQwenModelDownload("customvoice")
        rows = {row["key"]: row for row in controller.qwenModels}
        assert rows["customvoice"]["state"] == "unavailable"
        assert rows["customvoice"]["busy"] is False
        assert controller._qwen_operation == "cancelling"  # noqa: SLF001 - lane held until exit
        assert controller.qwenModelBusy is True
        harness.run_pending(0)  # the stale result must not land; lane unlocks on exit
        rows = {row["key"]: row for row in controller.qwenModels}
        assert rows["customvoice"]["state"] == "unavailable"
        assert controller.qwenModelBusy is False
        assert controller._qwen_operation is None  # noqa: SLF001

        # One operation owns the Qwen lane: while an install is in flight a
        # runtime install and a second model install are both refused.
        harness = ProfileHarness(tmp_path, deferred=True)
        controller = harness.controller
        controller.refreshQwenState()
        harness.run_pending(0)
        controller.installQwenModel("base")
        assert controller.qwenRuntimeBusy is True
        controller.installQwenRuntime()  # refused: the lane is taken
        controller.installQwenModel("customvoice")  # refused too
        rows = {row["key"]: row for row in controller.qwenModels}
        assert rows["customvoice"]["state"] == "unavailable"

    def test_repair_and_remove_per_row_and_shared_tree_kept(
        self,
        qcoreapp,
        tmp_path: Path,
        profiles: ProfileHarness,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pin_official_format(tmp_path)  # this suite wires the official install
        harness = ProfileHarness(
            tmp_path,
            model_error=RuntimeError("install metadata is corrupt"),
            install_status=QwenModelStatus(state="ready", installed_bytes=4_000),
        )
        controller = harness.controller
        controller.refreshQwenState()
        rows = {row["key"]: row for row in controller.qwenModels}
        assert rows["base"]["state"] == "failed"
        assert rows["base"]["error"] == "install metadata is corrupt"
        base = harness.manager_for("base")
        base.error = None  # the repair succeeds where the inspect failed
        controller.repairQwenModel("base")
        rows = {row["key"]: row for row in controller.qwenModels}
        assert rows["base"]["state"] == "ready"
        controller.removeQwenModel("base")
        rows = {row["key"]: row for row in controller.qwenModels}
        assert rows["base"]["state"] == "unavailable"
        # No other checkpoint is installed here, so the shared tree goes too.
        assert base.calls == [("repair", "started"), ("remove", "in_use=False,shared=True")]

        # While another checkpoint still needs the shared tree, a removal
        # keeps it.
        from vienetts_app.core import qwen_model_manager

        monkeypatch.setattr(
            qwen_model_manager, "installed_profiles", lambda root, manifest=None: ("base",)
        )
        controller = profiles.controller
        controller.refreshQwenState()
        controller.removeQwenModel("customvoice")
        assert profiles.manager_for("customvoice").calls == [
            ("remove", "in_use=False,shared=False")
        ]

    def test_remove_is_refused_while_a_qwen_engine_holds_that_model(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        harness = ProfileHarness.qwen_ready(tmp_path)
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        controller.generate("你好", "Vivian")
        assert harness.qwen_engines
        controller.removeQwenModel("customvoice")
        rows = {row["key"]: row for row in controller.qwenModels}
        assert rows["customvoice"]["state"] == "failed"
        assert "in use" in rows["customvoice"]["error"]
        action, flags = harness.manager_for("customvoice").calls[-1]
        assert action == "remove"
        assert flags.startswith("in_use=True")  # the loaded host is protected

    def test_offline_model_pack_import(self, profiles: ProfileHarness, tmp_path: Path) -> None:
        controller = profiles.controller
        controller.refreshQwenState()
        controller.importQwenModelPack("base", "")
        rows = {row["key"]: row for row in controller.qwenModels}
        assert "Chọn thư mục" in rows["base"]["error"]
        pack = tmp_path / "qwen-base-pack"
        pack.mkdir()
        controller.importQwenModelPack("base", str(pack))
        assert profiles.manager_for("base").offline_dirs == [pack]
        rows = {row["key"]: row for row in controller.qwenModels}
        assert rows["base"]["state"] == "ready"


# ── engine profiles (Phase 5 Task 5.2) ──────────────────────────────────────


class RecordingListener:
    """Listener seam stand-in: records exactly the events routed to it."""

    def __init__(self) -> None:
        self.progress: list[Any] = []
        self.chunks: list[Any] = []
        self.terminals: list[Any] = []

    def on_synthesis_progress(self, event: Any) -> None:
        self.progress.append(event)

    def on_synthesis_chunk(self, event: Any) -> None:
        self.chunks.append(event)

    def on_synthesis_terminal(self, event: Any) -> None:
        self.terminals.append(event)


class TestSubmissionContext:
    """Task 5.2: every submission snapshots one validated engine context."""

    # ── Text jobs ──────────────────────────────────────────────────────────

    def test_vieneu_submission_snapshots_the_context(self, qcoreapp, tmp_path: Path) -> None:
        write_settings_file(tmp_path, temperature=1.3, speed=1.2, silence_p=0.2)
        harness = ProfileHarness(tmp_path)
        controller = harness.controller
        controller.generate("xin chào", "Minh Đức")
        (job,) = harness.worker.submitted
        context = job.context
        assert context is not None
        assert context.profile == VIENEU
        assert context.language == ""  # the SDK takes no language argument
        assert context.voice_id == "Minh Đức"
        assert context.clone_id == ""
        assert context.generation.temperature == pytest.approx(1.3)
        assert context.generation.speed == pytest.approx(1.2)
        assert context.generation.silence_p == pytest.approx(0.2)
        assert context.model_revision.startswith("vieneu-official:")
        # The request carries the frozen identity — never a re-derivation of it.
        assert job.request.context == context
        assert job.request.voice == "Minh Đức"
        assert job.request.temperature == pytest.approx(1.3)
        assert controller.busy is True

    def test_qwen_customvoice_submission_uses_the_fixed_speaker(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        write_settings_file(tmp_path, qwen_model_format="official", temperature=1.4, speed=1.05)
        harness = ProfileHarness.qwen_ready(
            tmp_path, clones=(make_clone("c1", "Giọng Base", QWEN_BASE, transcript="xin chào"),)
        )
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        assert controller.setSynthesisLanguage("zh") is True
        controller.generate("你好", "Vivian")
        (job,) = harness.worker.submitted
        context = job.context
        assert context.profile == QWEN_CUSTOM
        assert context.language == "zh"
        assert context.voice_id == "Vivian"
        assert context.clone_id == ""
        assert (
            context.model_revision == engine_profiles.get_capabilities(QWEN_CUSTOM).model_revision
        )
        # CustomVoice declares no temperature control, so the job records the
        # engine default rather than a value the host would ignore.
        assert context.generation.temperature is None
        assert context.generation.speed == pytest.approx(1.05)
        assert job.request.voice == "Vivian"
        assert harness.engines == []  # one model owner at a time, ever

        # Base: an enrolled clone maps by name (and by raw id, which the QML
        # row may hand back) to its canonical clone_id. (Settle the in-flight
        # job first — the switch gate refuses while one runs.)
        harness.worker.fail_last(CANCELLED_MESSAGE)
        assert controller.switchEngineProfile(QWEN_BASE) is True
        controller.generate("xin chào", "Giọng Base")
        job = harness.worker.submitted[-1]
        context = job.context
        assert context.profile == QWEN_BASE
        assert context.clone_id == "c1"
        assert context.voice_id == ""  # Base has no fixed speakers
        assert job.request.voice is None
        controller.generate("lần hai", "c1")
        assert harness.worker.submitted[-1].context.clone_id == "c1"

    # ── refusals: nothing is queued and no engine is started ───────────────

    def test_unsupported_combinations_are_refused_before_admission(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        harness = ProfileHarness.qwen_ready(
            tmp_path, clones=(make_clone("c1", "Base clone", QWEN_BASE),)
        )
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        # An unknown fixed speaker, and Vietnamese (a language Qwen cannot serve).
        assert controller.submission_context_for("Giọng lạ") is None
        assert "unknown Qwen speaker" in controller.errorText
        assert controller.setSynthesisLanguage("vi") is False
        assert "không hỗ trợ ngôn ngữ vi" in controller.errorText
        controller.generate("你好", "Giọng lạ")
        assert harness.workers == []  # no engine, no worker, no job
        assert controller.busy is False
        assert controller.foregroundJobId == ""
        # Base: a CustomVoice fixed speaker, a blank voice, and a missing clone.
        assert controller.switchEngineProfile(QWEN_BASE) is True
        assert controller.submission_context_for("Vivian") is None
        assert "CustomVoice fixed speaker" in controller.errorText
        assert controller.submission_context_for("") is None
        assert "needs an enrolled clone" in controller.errorText
        assert controller.submission_context_for("Không tồn tại") is None
        # ... while the enrolled clone itself is accepted by name and by id.
        assert controller.submission_context_for("c1") is not None
        assert controller.submission_context_for("Base clone") is not None
        assert harness.workers == []  # still nothing started by a refusal

    def test_recent_voices_are_kept_per_profile_and_filtered_to_the_active_one(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        harness = ProfileHarness.qwen_ready(
            tmp_path,
            saved=["MyClone"],
            clones=(make_clone("c1", "Giọng Base", QWEN_BASE, transcript="xin chào"),),
        )
        controller = harness.controller
        fired: list[bool] = []
        controller.recentVoicesChanged.connect(lambda: fired.append(True))

        def submit(text: str, voice: str) -> None:
            controller.generate(text, voice)
            harness.worker.fail_last(CANCELLED_MESSAGE)

        submit("xin chào", "Minh Đức")
        submit("xin chào", "MyClone")
        assert [row["id"] for row in controller.recentVoices] == ["MyClone", "Minh Đức"]

        # CustomVoice: the VieNeu recents are not valid here and do not show;
        # the switch itself re-emits NOTIFY.
        emitted = len(fired)
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        assert len(fired) > emitted
        assert controller.recentVoices == []
        assert controller.setSynthesisLanguage("zh") is True
        controller.generate("你好", "Giọng lạ")  # refused by the gate
        assert controller.recentVoices == []
        submit("你好", "Vivian")
        (vivian,) = controller.recentVoices
        assert vivian["id"] == "Vivian" and vivian["cloned"] is False
        assert set(vivian) == {"id", "label", "name", "gender", "region", "style", "cloned"}

        # Base: a clone recorded by NAME is stored by its canonical clone id.
        assert controller.switchEngineProfile(QWEN_BASE) is True
        assert controller.recentVoices == []
        submit("xin chào", "Giọng Base")
        assert controller.recentVoices == [
            {
                "id": "c1",
                "label": "Giọng Base",
                "name": "Giọng Base",
                "gender": "",
                "region": "",
                "style": "",
                "cloned": True,
            }
        ]

        # Switching back finds each profile's own list intact.
        assert controller.switchEngineProfile(VIENEU) is True
        assert [row["id"] for row in controller.recentVoices] == ["MyClone", "Minh Đức"]
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        assert [row["id"] for row in controller.recentVoices] == ["Vivian"]
        assert harness.read_settings()["recent_voices"] == {
            VIENEU: ["MyClone", "Minh Đức"],
            QWEN_CUSTOM: ["Vivian"],
            QWEN_BASE: ["c1"],
        }

    # ── model-format variants (Task 2.2, qwen_gguf_engine_20260923) ─────────

    def test_an_official_submission_stamps_the_pytorch_variant(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        write_settings_file(tmp_path, qwen_model_format="official")
        harness = ProfileHarness.qwen_ready(tmp_path)
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        context = controller.submission_context_for("Vivian")
        assert context is not None
        assert context.model_format == "official"
        assert context.engine == "pytorch"
        assert context.quantization == ""
        assert context.resolved_device == ""

        # An explicit device selection stamps the resolved device.
        write_settings_file(tmp_path, qwen_device="cuda")
        harness = ProfileHarness.qwen_ready(tmp_path)
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        context = controller.submission_context_for("Vivian")
        assert context is not None
        assert context.resolved_device == "cuda"
        # "auto" is a selection, not a resolution — it stamps nothing.
        write_settings_file(tmp_path, qwen_device="auto")
        harness = ProfileHarness.qwen_ready(tmp_path)
        assert harness.controller.switchEngineProfile(QWEN_CUSTOM) is True
        assert harness.controller.submission_context_for("Vivian").resolved_device == ""

    def test_a_gguf_selection_stamps_the_native_variant_and_routes(
        self, qcoreapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The qwentts.cpp engine exists (Task 4.2): a GGUF selection stamps
        # the native variant and the verified installs wire the engine —
        # nothing here may be silently served by PyTorch.
        from vienetts_app.core import qwen_gguf_runtime_manifest as gguf_manifest

        # The cell assertion pins linux-x64; fake the host so it holds on any
        # dev machine (darwin resolves macos-arm64-* cells instead).
        monkeypatch.setattr(gguf_manifest.sys, "platform", "linux")
        monkeypatch.setattr(gguf_manifest.platform, "machine", lambda: "x86_64")
        write_settings_file(
            tmp_path,
            qwen_model_format="gguf",
            qwen_gguf_quantization="Q4_K_M",
            qwen_gguf_device="cpu",
        )
        harness = ProfileHarness.qwen_gguf_ready(tmp_path)
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        context = controller.submission_context_for("Vivian")
        assert context is not None
        assert context.model_format == "gguf"
        assert context.engine == "qwentts_cpp"
        assert context.quantization == "Q4_K_M"
        assert context.resolved_device == "cpu"
        controller.generate("你好", "Vivian")
        (engine,) = harness.qwen_gguf_engines
        runtime = harness.gguf_runtime_managers[0].status.location
        model = harness.gguf_model_managers[0].status.location
        assert engine.kwargs == {
            "profile": QWEN_CUSTOM,
            "runtime_dir": runtime.root,
            "talker_path": model.talker_path,
            "codec_path": model.tokenizer_path,
            "quantization": "Q4_K_M",
            "device": "cpu",
        }
        # The inspection pass and the engine build resolve the same cell.
        assert harness.gguf_runtime_cells
        assert set(harness.gguf_runtime_cells) == {"linux-x64-cpu"}
        (providers,) = harness.providers
        assert providers.provider_for(context).engine == "qwentts_cpp"
        # An official-stamped context cannot be served by this provider.
        from vienetts_app.core.engine import EngineProviderError
        from vienetts_app.core.qwen_variants import variant_for
        from vienetts_app.core.synthesis_context import context_for

        official = context_for(
            QWEN_CUSTOM,
            language="en",
            voice_id="Vivian",
            variant=variant_for(QWEN_CUSTOM, model_format="official"),
        )
        with pytest.raises(EngineProviderError):
            providers.provider_for(official)

    def test_a_gguf_selection_is_refused_until_the_runtime_and_model_install(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        # GGUF is routable, but nothing runs without the verified installs —
        # the refusal is the install reason, never a PyTorch fallback.
        write_settings_file(
            tmp_path,
            qwen_model_format="gguf",
            qwen_gguf_quantization="Q4_K_M",
            qwen_gguf_device="cpu",
        )
        harness = ProfileHarness.qwen_ready(tmp_path)  # official ready; no GGUF installs
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        context = controller.submission_context_for("Vivian")
        assert context is not None  # the context stamps; installs gate the build
        assert context.engine == "qwentts_cpp"
        controller.generate("你好", "Vivian")
        assert harness.workers == []  # refused before admission
        assert harness.qwen_gguf_engines == []
        assert "qwentts.cpp" in controller.errorText
        assert "not installed" in controller.errorText
        # Runtime ready but the model pair missing refuses the same way —
        # same settings dir, a pinned unavailable model status.
        from vienetts_app.core.qwen_gguf_models import QwenGgufModelStatus
        from vienetts_app.core.qwen_gguf_runtime import QwenGgufRuntimeStatus

        no_model = ProfileHarness(
            tmp_path,
            gguf_runtime_status=QwenGgufRuntimeStatus(
                state="ready", location=qwen_gguf_runtime_location(tmp_path)
            ),
            gguf_model_status=QwenGgufModelStatus(state="unavailable"),
        )
        controller = no_model.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        controller.generate("你好", "Vivian")
        assert no_model.qwen_gguf_engines == []
        assert "not installed" in controller.errorText
        # Switching back to the official format stamps the PyTorch variant
        # for the same voice — the format gate never strands a submission.
        no_model.controller._settings = replace(
            no_model.controller._settings, qwen_model_format="official"
        )
        context = no_model.controller.submission_context_for("Vivian")
        assert context is not None
        assert context.engine == "pytorch"

    def test_switch_clears_a_language_the_incoming_profile_cannot_serve(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        harness = ProfileHarness(tmp_path)
        controller = harness.controller
        emissions: list[str] = []
        controller.synthesisLanguageChanged.connect(lambda: emissions.append("lang"))
        assert controller.synthesisLanguage == ""  # VieNeu: no language argument
        assert controller.setSynthesisLanguage("vi") is True
        assert controller.synthesisLanguage == "vi"
        assert emissions == ["lang"]
        assert harness.read_settings()["synthesis_language"] == "vi"
        # A code the profile cannot serve is refused and never persisted.
        assert controller.setSynthesisLanguage("zh") is False
        assert "không hỗ trợ ngôn ngữ zh" in controller.errorText
        assert harness.read_settings()["synthesis_language"] == "vi"
        # The stored choice is profile-scoped: Qwen cannot serve Vietnamese, so
        # the switch drops it (memory and disk agree) and auto applies.
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        assert controller.synthesisLanguage == "auto"
        assert emissions == ["lang", "lang"]
        assert harness.read_settings()["synthesis_language"] == ""
        assert controller.setSynthesisLanguage("ja") is True
        assert harness.read_settings()["synthesis_language"] == "ja"
        # ... and switching back drops the Japanese choice for VieNeu.
        assert controller.switchEngineProfile(VIENEU) is True
        assert controller.synthesisLanguage == ""
        assert harness.read_settings()["synthesis_language"] == ""
        assert controller.setSynthesisLanguage("") is True  # reset is always valid

    # ── listener seam ──────────────────────────────────────────────────────

    def test_listener_submissions_snapshot_and_refuse(self, qcoreapp, tmp_path: Path) -> None:
        harness = ProfileHarness.qwen_ready(tmp_path)
        controller = harness.controller
        listener = RecordingListener()
        job_id = controller.submit_stream_for_listener("chương 1", "Minh Đức", listener)
        assert job_id is not None
        (job,) = harness.worker.submitted
        assert job.context is not None and job.context.profile == VIENEU
        assert job.request.voice == "Minh Đức"
        assert controller.busy is False  # listener work never owns the foreground
        harness.worker.terminal.emit(
            JobTerminal(
                job_id=job_id,
                owner="audiobook",
                state="completed",
                value=make_artifact(tmp_path / "chapter.wav", job_id),
            )
        )
        assert [event.job_id for event in listener.terminals] == [job_id]
        # A Qwen profile refuses an incompatible voice before any admission.
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        assert controller.submit_stream_for_listener("chương 2", "Giọng lạ", listener) is None
        assert "unknown Qwen speaker" in controller.errorText
        assert controller._listener_by_job_id == {}  # nothing was registered
        assert len(harness.worker.submitted) == 1  # nothing new was queued

        # The same refusal applies when the engine cannot start at all (no
        # Qwen installs): nothing registers, nothing is queued. (This harness
        # inherits the persisted QWEN_CUSTOM profile — refresh lands its
        # unavailable statuses instead of switching to it.)
        harness = ProfileHarness(tmp_path)  # Qwen model + runtime unavailable
        controller = harness.controller
        controller.refreshProfileState()
        listener = RecordingListener()
        assert controller.submit_stream_for_listener("chương 1", "Vivian", listener) is None
        assert "not installed" in controller.errorText
        assert controller._listener_by_job_id == {}
        assert harness.workers == []

    # ── audition cache identity (AC9) ──────────────────────────────────────

    def test_audition_cache_is_profile_and_language_scoped(self, qcoreapp, tmp_path: Path) -> None:
        harness = ProfileHarness.qwen_ready(tmp_path)
        controller = harness.controller
        vieneu_path = controller._audition_cache_path("Minh Đức")  # noqa: SLF001
        assert vieneu_path.parent == tmp_path / "auditions" / VIENEU
        # The name carries the render-identity digest + the sample digest, so
        # a variant/format change or a re-worded sample both move the key.
        assert re.fullmatch(r"Minh_Đức_[0-9a-f]{12}_[0-9a-f]{8}\.wav", vieneu_path.name)
        write_wav_file(np.full(480, 0.25, dtype=np.float32), vieneu_path)
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        playback = FakeFilePlayback()
        controller.attach_file_playback(playback)
        qwen_path = controller._audition_cache_path("Minh Đức")  # noqa: SLF001
        assert qwen_path != vieneu_path
        # The voice is not a Qwen speaker, so the combination is refused
        # outright — its cache key is the sentinel nothing ever writes to.
        assert qwen_path.parent == tmp_path / "auditions" / "_refused"
        # The VieNeu preview exists on disk, but this profile must never replay
        # it: the voice is not a Qwen speaker, so the gate refuses instead.
        controller.auditionVoice("Minh Đức")
        assert playback.played == []
        assert controller.auditionState == "idle"
        assert "unknown Qwen speaker" in controller.errorText
        # The language keys the file too, and a fresh audition snapshots the
        # active profile/language into its request.
        assert controller.setSynthesisLanguage("zh") is True
        zh_path = controller._audition_cache_path("Vivian")  # noqa: SLF001
        assert controller.setSynthesisLanguage("en") is True
        assert controller._audition_cache_path("Vivian") != zh_path  # noqa: SLF001
        assert controller.setSynthesisLanguage("zh") is True
        controller.auditionVoice("Vivian")
        job = harness.worker.submitted[-1]
        assert job.audition is True
        assert job.request.voice == "Vivian"
        assert job.request.context == job.context
        assert job.context.profile == QWEN_CUSTOM and job.context.language == "zh"
        # The preview is spoken in the job's language — never the Vietnamese
        # sample under a profile that has no Vietnamese.
        assert job.request.text == AUDITION_SAMPLE_TEXTS["zh"]
        assert job.request.text != AUDITION_SAMPLE_TEXTS["vi"]

    def test_audition_sample_text_follows_the_resolved_language(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        harness = ProfileHarness.qwen_ready(tmp_path)
        controller = harness.controller
        # VieNeu default (no stored language): Vietnamese-first, as before.
        controller.auditionVoice("Minh Đức")
        assert harness.worker.submitted[-1].request.text == AUDITION_SAMPLE_TEXTS["vi"]
        # VieNeu with English selected: an English preview, not Vietnamese.
        assert controller.setSynthesisLanguage("en") is True
        controller.auditionVoice("Hà Vy")
        job = harness.worker.submitted[-1]
        assert job.request.text == AUDITION_SAMPLE_TEXTS["en"]
        assert controller.setSynthesisLanguage("vi") is True
        controller.auditionVoice("Minh Đức")
        assert harness.worker.submitted[-1].request.text == AUDITION_SAMPLE_TEXTS["vi"]
        # Qwen's default "auto" (and any unknown code) falls back to English —
        # a language every Qwen profile renders.
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        assert controller.synthesisLanguage == "auto"
        controller.auditionVoice("Vivian")
        auto_job = harness.worker.submitted[-1]
        assert auto_job.request.text == AUDITION_SAMPLE_TEXTS["en"]
        assert auto_job.request.text != AUDITION_SAMPLE_TEXTS["vi"]

    def test_audition_sample_text_is_the_fixed_sentence_per_language(self) -> None:
        assert audition_sample_text("") == AUDITION_SAMPLE_TEXTS["vi"]
        assert audition_sample_text("vi") == AUDITION_SAMPLE_TEXTS["vi"]
        assert audition_sample_text("zh") == AUDITION_SAMPLE_TEXTS["zh"]
        assert audition_sample_text("VI") == AUDITION_SAMPLE_TEXTS["vi"]
        # Unknown/unsupported codes never emit the Vietnamese sentence: the
        # fallback must be renderable by every profile.
        assert audition_sample_text("auto") == AUDITION_SAMPLE_TEXTS["en"]
        assert audition_sample_text("xx") == AUDITION_SAMPLE_TEXTS["en"]
        # Every curated sample is in its own language (no Vietnamese leakage).
        for code, sample in AUDITION_SAMPLE_TEXTS.items():
            if code != "vi":
                assert sample != AUDITION_SAMPLE_TEXTS["vi"]

    # ── engine assembly ────────────────────────────────────────────────────

    def test_qwen_submission_builds_the_isolated_host_and_its_providers(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        from vienetts_app.core.engine import EngineProviders
        from vienetts_app.core.qwen_engine import QwenEngineProvider

        harness = ProfileHarness.qwen_ready(tmp_path)
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        controller.generate("你好", "Vivian")
        location = qwen_model_location(tmp_path)
        (engine,) = harness.qwen_engines
        assert engine.kwargs == {
            "profile": QWEN_CUSTOM,
            "model_dir": location.profile_dir,
            "shared_dir": location.shared_dir,
            "device": "cuda",  # resolved off-thread by the post-switch inspection
            "runtime_dir": qwen_runtime_location(tmp_path).site_packages,
        }
        (providers,) = harness.providers
        assert isinstance(providers, EngineProviders)
        assert list(providers.by_profile) == [QWEN_CUSTOM]
        assert providers.default is providers.by_profile[QWEN_CUSTOM]
        context = harness.worker.submitted[-1].context
        assert isinstance(providers.provider_for(context), QwenEngineProvider)

    def test_qwen_submission_refuses_until_model_runtime_and_device_resolve(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        # Model missing: the actionable install reason is what the user sees.
        (tmp_path / "no-model").mkdir()
        pin_official_format(tmp_path / "no-model")  # this suite wires the official install
        missing_model = ProfileHarness(tmp_path / "no-model")
        controller = missing_model.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        controller.generate("你好", "Vivian")
        assert missing_model.workers == [] and missing_model.qwen_engines == []
        assert controller.busy is False
        assert "is not installed" in controller.errorText
        # Model ready, managed runtime missing.
        (tmp_path / "no-runtime").mkdir()
        pin_official_format(tmp_path / "no-runtime")
        no_runtime = ProfileHarness(
            tmp_path / "no-runtime",
            model_status=QwenModelStatus(
                state="ready", location=qwen_model_location(tmp_path / "no-runtime")
            ),
            clones=(make_clone("c1", "Base clone", QWEN_BASE),),
        )
        controller = no_runtime.controller
        assert controller.switchEngineProfile(QWEN_BASE) is True
        controller.generate("xin chào", "c1")
        assert no_runtime.workers == [] and no_runtime.qwen_engines == []
        assert "runtime is not installed" in controller.errorText
        # Everything installed, but the device resolve has not landed yet: the
        # submission is refused (and re-kicked) instead of guessing a device.
        (tmp_path / "deferred").mkdir()
        deferred = ProfileHarness.qwen_ready(tmp_path / "deferred", deferred=True)
        controller = deferred.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        assert controller.engineDevice == "checking"
        controller.generate("你好", "Vivian")
        assert deferred.workers == [] and deferred.qwen_engines == []
        assert "still resolving its compute device" in controller.errorText
        assert len(deferred.pending) == 2  # the resolve was kicked again

    def test_switching_back_to_vieneu_drops_the_provider_set(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        harness = ProfileHarness.qwen_ready(tmp_path)
        controller = harness.controller
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        controller.generate("你好", "Vivian")
        assert harness.providers[-1] is not None
        harness.worker.fail_last("boom")  # release the foreground job
        assert controller.switchEngineProfile(VIENEU) is True
        controller.generate("xin chào", "Minh Đức")
        assert len(harness.engines) == 1  # a VieNeu engine, no Qwen host
        assert harness.providers[-1] is None  # the worker's single-engine default
        assert harness.worker.submitted[-1].context.profile == VIENEU


class TestBatchProfileGate:
    """Task 5.2: queued Paragraph work blocks a profile switch end to end."""

    def test_switch_refused_while_a_batch_run_is_queued(self, qcoreapp, tmp_path: Path) -> None:
        from vienetts_app.ui.batch_controller import BatchFileController

        harness = ProfileHarness.qwen_ready(tmp_path)
        controller = harness.controller
        batch = BatchFileController(
            controller,
            data_dir=tmp_path,
            player_factory=FakeFilePlayback,
            bg_runner=run_sync,
        )
        document = tmp_path / "chương.txt"
        document.write_text("nội dung chương", encoding="utf-8")
        batch.addFiles([str(document)])
        batch.runAll()
        (job,) = harness.worker.submitted
        assert job.context is not None and job.context.profile == VIENEU
        assert batch.items[0]["profile"] == VIENEU
        # Bulk work never owns the foreground, so busy alone would not gate it.
        assert controller.busy is False
        harness.worker.pending_work = True  # the queued job, as the real worker reports
        assert controller.switchEngineProfile(QWEN_CUSTOM) is False
        assert "Không thể đổi engine" in controller.errorText
        assert controller.engineProfile == VIENEU
        assert batch.items[0]["status"] == "rendering"  # the refusal left it alone
        # Cancelling returns the entry to pending, and the switch goes through.
        batch.cancel()
        assert batch.items[0]["status"] == "pending"
        harness.worker.pending_work = False
        assert controller.switchEngineProfile(QWEN_CUSTOM) is True
        assert controller.engineProfile == QWEN_CUSTOM


class _SettlingBackground:
    """Deferred bg_runner whose settle() routes a raised work to on_error."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, Any, Any]] = []

    def __call__(self, work, done, _parent, *, on_error=None) -> None:
        self.calls.append((work, done, on_error))

    def settle(self, index: int = 0) -> None:
        work, done, on_error = self.calls.pop(index)
        try:
            result = work()
        except Exception as exc:  # noqa: BLE001 - mirrors the pool bridge
            on_error(exc)
            return
        done(result)


class TestQwenEnginePreparation:
    """Qwen install inspection runs on the pool; submissions wait for it."""

    @staticmethod
    def _preparing(tmp_path: Path, **kwargs: Any) -> tuple[ProfileHarness, _SettlingBackground]:
        harness = ProfileHarness.qwen_ready(tmp_path, **kwargs)
        assert harness.controller.switchEngineProfile(QWEN_CUSTOM) is True
        background = _SettlingBackground()
        harness.controller._run_bg = background  # noqa: SLF001
        return harness, background

    @staticmethod
    def _inspections(harness: ProfileHarness) -> int:
        return sum(manager.inspections for manager in harness.model_managers)

    def test_a_submission_queues_until_the_inspection_lands(self, qcoreapp, tmp_path: Path) -> None:
        harness, background = self._preparing(tmp_path)
        controller = harness.controller
        before = self._inspections(harness)
        notified: list[bool] = []
        controller.preparingEngineChanged.connect(
            lambda: notified.append(controller.preparingEngine)
        )

        controller.generate("你好", "Vivian")

        assert controller.preparingEngine is True
        assert controller.busy is True
        assert controller.foregroundJobState == "queued"  # drives the "preparing" hint
        assert self._inspections(harness) == before  # nothing inspected in the slot
        assert harness.workers == [] and harness.qwen_engines == []

        background.settle()
        assert self._inspections(harness) == before + 1
        assert controller.preparingEngine is False
        assert notified == [True, False]
        assert len(harness.qwen_engines) == 1
        (job,) = harness.worker.submitted
        assert job.id == controller.foregroundJobId

    def test_a_failed_inspection_surfaces_the_install_reason(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        harness, background = self._preparing(
            tmp_path, model_status=QwenModelStatus(state="unavailable")
        )
        controller = harness.controller

        controller.generate("你好", "Vivian")
        assert controller.errorText == ""
        background.settle()

        assert "is not installed" in controller.errorText
        assert controller.busy is False
        assert controller.preparingEngine is False
        assert harness.workers == [] and harness.qwen_engines == []

    def test_abandoned_preparation_never_leaves_a_live_engine(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        """A teardown mid-preparation drops the stale result; a cancelled
        queued job terminalizes without ever reaching the engine."""
        harness, background = self._preparing(tmp_path)
        controller = harness.controller

        controller.prewarm_engine()  # a warmup is not pending work: switching stays free
        assert controller.preparingEngine is True
        assert controller.switchEngineProfile(VIENEU) is True
        assert controller.preparingEngine is False
        background.settle()

        assert harness.qwen_engines == []
        assert harness.workers == []

        # Cancel while a job is queued behind the preparation.
        (tmp_path / "case-b").mkdir()
        harness, background = self._preparing(tmp_path / "case-b")
        controller = harness.controller
        controller.generate("你好", "Vivian")

        controller.cancel()
        assert controller.busy is False
        assert controller.foregroundJobState == "cancelled"
        background.settle()

        assert harness.worker.submitted == []  # the engine is ready, the job is gone


class TestVerifyQwenFiles:
    """Settings "Verify files": a full re-hash, off the GUI thread."""

    def test_verify_runs_full_inspections_off_thread_and_reports(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        harness, background = TestQwenEnginePreparation._preparing(tmp_path)
        controller = harness.controller
        finished: list[tuple[bool, str]] = []
        controller.qwenVerifyFinished.connect(lambda ok, msg: finished.append((ok, msg)))
        model = harness.model_managers[0]
        modes_before = list(model.modes)

        assert controller.verifyQwenFiles() is True
        assert controller.qwenVerifying is True
        assert model.modes == modes_before  # nothing hashed in the slot
        assert controller.verifyQwenFiles() is False  # one verify at a time

        background.settle()
        assert "full" in model.modes[len(modes_before) :]
        assert controller.qwenVerifying is False
        assert finished == [(True, controller.qwenVerifyMessage)]
        assert "khớp" in controller.qwenVerifyMessage

        # A corrupt model surfaces the manager's error.
        (tmp_path / "case-b").mkdir()
        harness, background = TestQwenEnginePreparation._preparing(tmp_path / "case-b")
        controller = harness.controller
        model = harness.model_managers[0]

        assert controller.verifyQwenFiles() is True
        model.status = QwenModelStatus(state="failed", error="profile is incomplete: model.bin")
        background.settle()

        assert "profile is incomplete: model.bin" in controller.qwenVerifyMessage
        assert controller.qwenVerifying is False

        # Without a Qwen profile there is nothing to verify.
        (tmp_path / "case-c").mkdir()
        harness = ProfileHarness.qwen_ready(tmp_path / "case-c")
        assert harness.controller.verifyQwenFiles() is False
        assert harness.controller.errorText != ""


class TestTask52ControllerHardening:
    """Task 5.2: lane locks, state integrity, snapshots, playhead clock & full quit cancel."""

    def test_qwen_cancel_holds_lane_lock_until_worker_exits(
        self, qcoreapp, tmp_path: Path, x64_host: None
    ) -> None:
        # 1) Runtime install cancel holds _qwen_operation="cancelling" until on_done unwinds.
        case_a = tmp_path / "runtime"
        case_a.mkdir()
        pin_official_format(case_a)
        harness = ProfileHarness(case_a, deferred=True)
        controller = harness.controller
        controller.setQwenDevice("cpu")
        harness.run_pending(0)
        assert controller.qwenRuntimeBusy is False

        controller.installQwenRuntime()
        assert controller.qwenRuntimeState == "downloading"
        assert controller.qwenRuntimeBusy is True
        controller.cancelQwenRuntimeInstall()
        assert controller.qwenRuntimeState == "unavailable"
        assert controller._qwen_operation == "cancelling"  # noqa: SLF001
        assert controller.qwenRuntimeBusy is True
        assert controller.qwenModelBusy is True

        # Concurrent ops are refused while the cancelled worker is still unwinding.
        pending_before = len(harness.pending)
        controller.installQwenRuntime()
        controller.installQwenModel("base")
        controller.refreshQwenState()
        assert len(harness.pending) == pending_before

        # Once the unwinding worker lands, stale status is dropped and lane unlocks.
        harness.run_pending(0)
        assert controller.qwenRuntimeState == "unavailable"
        assert controller._qwen_operation is None  # noqa: SLF001
        assert controller.qwenRuntimeBusy is False
        assert controller.qwenModelBusy is False

        # A fresh install is now admitted cleanly.
        controller.installQwenRuntime()
        assert controller.qwenRuntimeState == "downloading"
        harness.run_pending(0)
        assert controller.qwenRuntimeState == "ready"

        # 2) Model download cancel also holds the lane until worker exits (including on_error).
        case_b = tmp_path / "model"
        case_b.mkdir()
        pin_official_format(case_b)
        harness_b = ProfileHarness(case_b, deferred=True)
        ctrl_b = harness_b.controller
        ctrl_b.refreshQwenState()
        harness_b.run_pending(0)

        bg_b = _DeferredBackground()
        ctrl_b._run_bg = bg_b  # noqa: SLF001
        ctrl_b.installQwenModel("customvoice")
        assert ctrl_b.qwenModelBusy is True
        ctrl_b.cancelQwenModelDownload("customvoice")
        assert ctrl_b._qwen_operation == "cancelling"  # noqa: SLF001
        assert ctrl_b.qwenModelBusy is True
        assert ctrl_b.qwenRuntimeBusy is True
        calls_before = len(bg_b.calls)
        ctrl_b.installQwenModel("base")
        ctrl_b.installQwenRuntime()
        assert len(bg_b.calls) == calls_before

        # Simulate the unwinding worker failing on_error: lane must still release.
        _work, _on_done, on_error = bg_b.calls.pop(0)
        assert on_error is not None
        on_error(RuntimeError("cancelled mid-stream"))
        assert ctrl_b._qwen_operation is None  # noqa: SLF001
        assert ctrl_b.qwenModelBusy is False
        assert ctrl_b.qwenRuntimeBusy is False
        rows = {row["key"]: row for row in ctrl_b.qwenModels}
        assert rows["customvoice"]["state"] == "unavailable"

    def test_refresh_model_state_during_download_or_import_never_wedges_downloading(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        # Official download: pre-existing inspect landing mid-download + refreshModelState
        # called mid-download must neither clobber progress nor wedge _model_downloading.
        manager = _FakeModelManager(status=_model_status("unavailable"))
        manager.queue_statuses(_model_status("ready", location=_FakeModelLocation(tmp_path)._inner))
        background = _DeferredBackground()
        harness = Harness(tmp_path)
        harness.controller._model_manager = manager  # noqa: SLF001
        harness.controller._run_bg = background  # noqa: SLF001

        harness.controller.refreshModelState()  # job 0: pre-download inspect
        harness.controller.downloadOfficialModel()  # job 1: active download
        assert harness.controller._model_downloading is True  # noqa: SLF001
        assert harness.controller.modelState == "downloading"

        # A refresh requested while downloading is ignored (no new inspect queued).
        calls_during = len(background.calls)
        harness.controller.refreshModelState()
        assert len(background.calls) == calls_during

        # Pre-download inspect landing late must not overwrite "downloading" or wedge state.
        background.complete(0)
        assert harness.controller.modelState == "downloading"
        assert harness.controller._model_downloading is True  # noqa: SLF001

        # Download completion finishes cleanly and clears _model_downloading.
        background.complete(0)
        assert harness.controller.modelState == "ready"
        assert harness.controller._model_downloading is False  # noqa: SLF001

        # Same guarantee for importOfflinePack().
        pack_dir = tmp_path / "offline-pack"
        pack_dir.mkdir()
        manager.install_offline_pack = lambda _src: _model_status(  # type: ignore[attr-defined]
            "ready", location=_FakeModelLocation(tmp_path)._inner
        )
        harness.controller.importOfflinePack(str(pack_dir))
        assert harness.controller._model_downloading is True  # noqa: SLF001
        calls_during = len(background.calls)
        harness.controller.refreshModelState()
        assert len(background.calls) == calls_during
        background.complete(0)
        assert harness.controller.modelState == "ready"
        assert harness.controller._model_downloading is False  # noqa: SLF001

    def test_temperature_emits_signal_and_set_setting_rolls_back_on_oserror(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import vienetts_app.ui.controller as controller_module

        temp_signals: list[float] = []
        harness.controller.temperatureChanged.connect(
            lambda: temp_signals.append(harness.controller.temperature)
        )
        harness.controller.temperature = 0.85
        assert temp_signals == [pytest.approx(0.85)]

        # Build an engine under the current precision ("int8"), then fail persistence.
        harness.controller.generate("warm up", "")
        harness.worker.fail_last("done")
        built_engine = harness.controller._engine  # noqa: SLF001
        assert built_engine is not None
        precision_signals: list[str] = []
        harness.controller.precisionChanged.connect(
            lambda: precision_signals.append(harness.controller.precision)
        )

        def boom(_settings, _data_dir):
            raise OSError("read-only filesystem")

        monkeypatch.setattr(controller_module, "save_settings", boom)
        harness.controller.precision = "fp32"

        # Python settings, QML signals, and engine stay in lockstep on failure.
        assert harness.controller.precision == "int8"
        assert precision_signals == []
        assert harness.controller._engine is built_engine  # noqa: SLF001
        assert built_engine.closed is False
        assert "Could not save settings" in harness.controller.errorText

    def test_qwen_inspection_and_removal_snapshot_gui_state_before_pool_work(
        self, qcoreapp, tmp_path: Path, x64_host: None
    ) -> None:
        # 1) _start_qwen_inspection snapshots format/settings before submitting work().
        case_a = tmp_path / "inspect"
        case_a.mkdir()
        pin_official_format(case_a)
        harness = ProfileHarness(case_a, deferred=True)
        ctrl = harness.controller
        ctrl.refreshQwenState()
        # Mutate settings to GGUF AFTER submitting work(), BEFORE the pool thread executes it.
        ctrl._settings = replace(ctrl._settings, qwen_model_format="gguf")  # noqa: SLF001
        work, _on_done = harness.pending.pop(0)
        result = work()
        # Official format keyspace ("linux-x64-..." + bare model keys), NOT GGUF.
        _gen, _pgen, _active, _dev, key, _runtime, models, _hw = result
        assert "customvoice" in models and "base" in models
        assert not any("-" in model_key for model_key in models)
        assert key in ("", "linux-x64-cpu", "linux-x64-cuda")

        # 2) _qwen_model_removal_flags snapshots in_use on the GUI thread before pool work().
        case_b = tmp_path / "remove"
        case_b.mkdir()
        pin_official_format(case_b)
        harness_b = ProfileHarness(
            case_b,
            model_status=QwenModelStatus(state="ready", installed_bytes=4_000),
            runtime_status=QwenRuntimeStatus(state="ready", installed_bytes=2_000),
            deferred=True,
        )
        ctrl_b = harness_b.controller
        ctrl_b.setQwenDevice("cpu")
        harness_b.run_pending(0)
        assert ctrl_b.switchEngineProfile(QWEN_CUSTOM) is True
        harness_b.run_pending(0)
        ctrl_b._engine = FakeQwenEngine(profile=QWEN_CUSTOM)  # noqa: SLF001

        ctrl_b.removeQwenModel("customvoice")
        # Mutate GUI-thread engine/profile BEFORE the worker thread runs remove().
        ctrl_b._engine = None  # noqa: SLF001
        ctrl_b._active_profile = VIENEU  # noqa: SLF001
        harness_b.run_pending(0)
        assert harness_b.manager_for("customvoice").calls == [("remove", "in_use=True,shared=True")]

    def test_resolve_torch_availability_async_uses_bg_runner_and_generation_guard(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        from vienetts_app.core.detector import TorchProbe

        probe_calls: list[int] = []

        def fake_probe() -> TorchProbe:
            probe_calls.append(1)
            return TorchProbe(installed=True, cuda_available=True)

        background = _DeferredBackground()
        controller = _cuda_controller(
            tmp_path,
            _FakeCudaFactory(_FakeCudaManager()),
            background=background,
            torch_probe=fake_probe,
        )
        notified: list[bool] = []
        controller.torchAvailableChanged.connect(lambda: notified.append(controller.torchAvailable))

        # Runs through self._run_bg (not raw threading.Thread).
        controller.resolveTorchAvailabilityAsync()
        assert len(background.calls) == 1
        assert probe_calls == []

        # A stale probe superseded by a newer generation is dropped cleanly.
        controller._torch_probe_generation += 1  # noqa: SLF001
        background.complete(0)
        assert probe_calls == [1]
        assert controller._torch_available is None  # noqa: SLF001
        assert notified == []

        # A fresh probe lands on the GUI thread and emits torchAvailableChanged.
        controller.resolveTorchAvailabilityAsync()
        assert len(background.calls) == 1
        background.complete(0)
        assert controller._torch_available is True  # noqa: SLF001
        assert notified == [True]

    def test_replay_position_timer_stops_on_first_real_player_position_tick(
        self, harness: Harness, tmp_path: Path
    ) -> None:
        harness.controller.generate("hi", "")
        job = harness.worker.submitted[-1]
        artifact = make_artifact(tmp_path / "clock.wav", job.id, samples=48_000)  # 1000 ms
        harness.worker.complete_last(artifact)
        playback = FakeFilePlayback()
        harness.controller.attach_file_playback(playback)

        # Fallback timer starts on replay for players that never emit positionChanged.
        assert harness.controller.replay() is True
        assert harness.controller._replay_pos_timer.isActive() is True  # noqa: SLF001

        # First real QMediaPlayer.positionChanged stops the fallback timer.
        playback.positionChanged.emit(250)
        assert harness.controller._replay_pos_timer.isActive() is False  # noqa: SLF001
        assert harness.controller.replayPosition == pytest.approx(0.25)

        # Pause/resume/seek keep the fallback timer off while real clock owns playback.
        harness.controller.pauseReplay()
        assert harness.controller.replayPosition == pytest.approx(0.25)
        harness.controller.resumeReplay()
        assert harness.controller._replay_pos_timer.isActive() is False  # noqa: SLF001
        assert harness.controller.seekReplay(0.75) is True
        assert harness.controller._replay_pos_timer.isActive() is False  # noqa: SLF001
        assert harness.controller.replayPosition == pytest.approx(0.75)

        # Next replay re-arms the fallback timer cleanly until a real tick arrives.
        harness.controller.stopReplay()
        assert harness.controller.replay() is True
        assert harness.controller._replay_pos_timer.isActive() is True  # noqa: SLF001
        harness.controller.stopReplay()

    def test_shutdown_latches_cancels_all_download_lanes_and_force_closes_retired_qwen_hosts(
        self, qcoreapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import vienetts_app.ui.controller as controller_module

        # 1) All 4 ASR/diarization downloaders wire cancel_check & handle cancellation cleanly.
        monkeypatch.setattr(
            ai_models,
            "available_audiocpp_variants",
            lambda: {"cpu": object(), "cuda12.4": object()},
        )
        monkeypatch.setattr(ai_models, "available_whisper_cpp_variants", lambda: {"cpu": object()})
        monkeypatch.setattr(ai_models, "is_whisper_cpp_installed", lambda _d=None: False)
        monkeypatch.setattr(ai_models, "is_audiocpp_installed", lambda _d=None: False)

        recorded_checks: dict[str, Any] = {}
        model_called_after_runtime_cancel: list[str] = []

        def stub_whisper_runtime(_data_dir, *, cancel_check=None, **_kw):
            recorded_checks["whisper_runtime"] = cancel_check
            if cancel_check is not None and cancel_check():
                raise ai_models.AiModelDownloadCancelled("cancelled whisper runtime")
            return tmp_path / "whisper-cli"

        def stub_asr_model(_model_id, _data_dir, *, cancel_check=None, **_kw):
            recorded_checks["asr_model"] = cancel_check
            model_called_after_runtime_cancel.append("asr")
            if cancel_check is not None and cancel_check():
                raise ai_models.AiModelDownloadCancelled("cancelled asr model")
            return tmp_path / "ggml-base.bin"

        def stub_audiocpp_runtime(_data_dir, *, cancel_check=None, **_kw):
            recorded_checks["audiocpp_runtime"] = cancel_check
            if cancel_check is not None and cancel_check():
                raise ai_models.AiModelDownloadCancelled("cancelled audiocpp runtime")
            return tmp_path / "audiocpp_cli"

        def stub_diar_model(_model_id, _data_dir, *, cancel_check=None, **_kw):
            recorded_checks["diar_model"] = cancel_check
            model_called_after_runtime_cancel.append("diar")
            if cancel_check is not None and cancel_check():
                raise ai_models.AiModelDownloadCancelled("cancelled diar model")
            return tmp_path / "nemotron.gguf"

        monkeypatch.setattr(ai_models, "download_whisper_cpp_runtime", stub_whisper_runtime)
        monkeypatch.setattr(ai_models, "download_asr_model", stub_asr_model)
        monkeypatch.setattr(ai_models, "download_audiocpp_runtime", stub_audiocpp_runtime)
        monkeypatch.setattr(ai_models, "download_diarization_model", stub_diar_model)

        # Case A: downloadAsrModel & downloadDiarizationModel abort during runtime step on quit.
        bg_a = _DeferredBackground()
        ctrl_a = AppController(data_dir=tmp_path / "dl-a", bg_runner=bg_a)
        assert ctrl_a.downloadAsrModel() is True
        assert ctrl_a.downloadDiarizationModel() is True
        # Internal teardown does NOT latch _shutting_down or cancel downloads.
        ctrl_a.shutdown(drain_pool=False)
        assert ctrl_a._shutting_down is False  # noqa: SLF001
        assert ctrl_a._model_cancel.is_set() is False  # noqa: SLF001
        assert ctrl_a._qwen_cancel.is_set() is False  # noqa: SLF001

        # Final quit latches _shutting_down and cancels all download lanes.
        ctrl_a.shutdown(drain_pool=True)
        assert ctrl_a._shutting_down is True  # noqa: SLF001
        assert ctrl_a._model_cancel.is_set() is True  # noqa: SLF001
        assert ctrl_a._qwen_cancel.is_set() is True  # noqa: SLF001
        assert ctrl_a._cuda_runtime_cancel.is_set() is True  # noqa: SLF001
        assert ctrl_a._media_download_cancel.is_set() is True  # noqa: SLF001

        for work, _done, on_error in list(bg_a.calls):
            with pytest.raises(ai_models.AiModelDownloadCancelled) as exc_info:
                work()
            assert on_error is not None
            on_error(exc_info.value)
        bg_a.calls.clear()
        assert model_called_after_runtime_cancel == []  # runtime cancel aborts before model step
        assert ctrl_a.asrDownloadBusy is False
        assert ctrl_a.diarizationDownloadBusy is False
        assert ctrl_a.asrDownloadStatus == ""
        assert ctrl_a.diarizationDownloadStatus == ""
        assert ctrl_a.errorText == ""

        # Case B: standalone runtime + model-only downloaders also wire cancel_check cleanly.
        monkeypatch.setattr(ai_models, "is_whisper_cpp_installed", lambda _d=None: True)
        monkeypatch.setattr(ai_models, "is_audiocpp_installed", lambda _d=None: True)
        bg_b = _DeferredBackground()
        ctrl_b = AppController(data_dir=tmp_path / "dl-b", bg_runner=bg_b)
        assert ctrl_b.downloadAsrModel() is True
        assert ctrl_b.downloadDiarizationModel() is True
        ctrl_b.shutdown(drain_pool=True)
        for work, _done, on_error in list(bg_b.calls):
            with pytest.raises(ai_models.AiModelDownloadCancelled) as exc_info:
                work()
            assert on_error is not None
            on_error(exc_info.value)
        bg_b.calls.clear()
        assert ctrl_b.asrDownloadBusy is False and ctrl_b.asrDownloadStatus == ""
        assert ctrl_b.diarizationDownloadBusy is False and ctrl_b.diarizationDownloadStatus == ""

        bg_c = _DeferredBackground()
        ctrl_c = AppController(data_dir=tmp_path / "dl-c", bg_runner=bg_c)
        assert ctrl_c.downloadWhisperCppRuntime() is True
        assert ctrl_c.downloadAudiocppRuntime() is True
        ctrl_c.shutdown(drain_pool=True)
        for work, _done, on_error in list(bg_c.calls):
            with pytest.raises(ai_models.AiModelDownloadCancelled) as exc_info:
                work()
            assert on_error is not None
            on_error(exc_info.value)
        bg_c.calls.clear()
        assert ctrl_c.asrDownloadBusy is False and ctrl_c.asrDownloadStatus == ""
        assert ctrl_c.diarizationDownloadBusy is False and ctrl_c.diarizationDownloadStatus == ""
        assert set(recorded_checks) == {
            "whisper_runtime",
            "asr_model",
            "audiocpp_runtime",
            "diar_model",
        }
        assert all(callable(fn) for fn in recorded_checks.values())

        # Late timers/callbacks/downloads after shutdown(drain_pool=True) are no-ops.
        ctrl_c.prewarm_engine()
        ctrl_c.resolveTorchAvailabilityAsync()
        ctrl_c.refreshModelState()
        ctrl_c.refreshProfileState()
        ctrl_c.refreshQwenState()
        ctrl_c.refreshCudaRuntimeState()
        ctrl_c.checkForUpdatesStartup()
        ctrl_c.downloadOfficialModel()
        assert ctrl_c.downloadAsrModel() is False
        assert ctrl_c.downloadWhisperCppRuntime() is False
        assert ctrl_c.downloadDiarizationModel() is False
        assert ctrl_c.downloadAudiocppRuntime() is False
        assert ctrl_c.downloadAudioModel(ai_models.SILERO_VAD_MODEL_ID) is False
        assert ctrl_c.installFfmpegRuntime() is False
        assert bg_c.calls == []
        assert ctrl_c._worker is None  # noqa: SLF001

        # 2) Active + retired subprocess-backed Qwen hosts are force-closed BEFORE pool drain.
        events: list[str] = []

        class StuckQwenEngine(FakeQwenEngine):
            def __init__(self, label: str, engine_id: str, owner_worker: Any) -> None:
                super().__init__(profile=QWEN_CUSTOM)
                self.label = label
                self.engine_id = engine_id
                self._owner_worker = owner_worker

            def close(self) -> None:
                super().close()
                events.append(f"close:{self.label}")
                # Closing the subprocess pipe unblocks the worker thread.
                self._owner_worker.running = False

        class StuckWorker(FakeWorker):
            def __init__(self, label: str, engine: Any) -> None:
                super().__init__(engine)
                self.label = label
                self.running = True

            def isRunning(self) -> bool:
                return self.running

            def stop(self, timeout_ms: int = 5000) -> bool:
                events.append(f"stop:{self.label}:{timeout_ms}")
                return super().stop(timeout_ms=timeout_ms)

        monkeypatch.setattr(
            controller_module,
            "drain_thread_pool",
            lambda *a, **k: events.append("drain_pool") or True,
        )
        ctrl_q = AppController(data_dir=tmp_path / "qwen-quit", bg_runner=run_sync)
        retired_worker = StuckWorker("retired", None)
        retired_engine = StuckQwenEngine("retired", "qwentts_cpp", retired_worker)
        retired_worker.engine = retired_engine
        active_worker = StuckWorker("active", None)
        active_engine = StuckQwenEngine("active", "pytorch", active_worker)
        active_worker.engine = active_engine

        ctrl_q._retired_workers.append((retired_worker, retired_engine))  # noqa: SLF001
        ctrl_q._worker = active_worker  # noqa: SLF001
        ctrl_q._engine = active_engine  # noqa: SLF001

        ctrl_q.shutdown(drain_pool=True)

        assert retired_engine.closed is True
        assert active_engine.closed is True
        assert retired_worker.isRunning() is False
        assert active_worker.isRunning() is False
        assert ctrl_q._retired_workers == []  # noqa: SLF001
        assert ctrl_q._retire_timer.isActive() is False  # noqa: SLF001
        drain_idx = events.index("drain_pool")
        assert events.index("close:retired") < drain_idx
        assert events.index("close:active") < drain_idx


class _RecordingPoolRunner:
    """bg_runner double recording the requested workload pool lane per job."""

    def __init__(self, *, defer: bool = False) -> None:
        self.defer = defer
        self.pools: list[str] = []
        self.jobs: list[tuple[Any, Any, Any]] = []

    def __call__(self, work, on_done, parent, *, on_error=None, pool: str = "interactive") -> None:
        self.pools.append(pool)
        if self.defer:
            self.jobs.append((work, on_done, on_error))
            return
        run_sync(work, on_done, parent, on_error=on_error, pool=pool)

    def run_one(self, index: int = 0) -> None:
        work, on_done, on_error = self.jobs.pop(index)
        try:
            result = work()
        except Exception as exc:  # noqa: BLE001 - mirrors bg_ops
            if on_error is not None:
                on_error(exc)
                return
            raise
        on_done(result)

    def drain(self) -> None:
        while self.jobs:
            self.run_one(0)


class TestControllerPerfTask53:
    """Task 5.3: GUI-thread offloads, cached probes, pool routing & qwenModelsModel."""

    def test_audiocpp_available_variants_uses_cached_cuda_probe_zero_gui_nvidia_smi(
        self, qcoreapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vienetts_app.core import detector

        # Simulate Windows so available_audiocpp_variants() would invoke nvidia-smi if
        # driver_cuda_version were omitted.
        monkeypatch.setattr(ai_models.sys, "platform", "win32")
        ai_models._nvidia_driver_cuda_version.cache_clear()  # noqa: SLF001

        sync_probes: list[int] = []

        def forbid_sync_probe(*_a, **_k):
            sync_probes.append(1)
            raise AssertionError("synchronous probe_cuda_driver() must never run on GUI thread")

        monkeypatch.setattr(detector, "probe_cuda_driver", forbid_sync_probe)

        runner = _RecordingPoolRunner(defer=True)
        controller = AppController(
            data_dir=tmp_path,
            bg_runner=runner,
            cuda_runtime_manager_factory=lambda _root: _FakeCudaManager(),
            cuda_driver_probe=lambda: CudaDriverProbe(available=True, cuda_version="12.4"),
        )
        notified: list[int] = []
        controller.aiModelsInstallChanged.connect(lambda: notified.append(1))

        # Before async probe lands: zero sync probes, base CPU/Vulkan variants only.
        assert controller.audiocppAvailableVariants == ["cpu", "vulkan"]
        assert controller.audiocppUnavailableReason == ""
        assert sync_probes == []

        # Once async CudaDriverProbe lands, CUDA variants appear and notify fires.
        controller.refreshCudaRuntimeState()
        assert sync_probes == []
        runner.drain()
        assert sync_probes == []
        assert "cuda12.4" in controller.audiocppAvailableVariants
        assert controller.audiocppUnavailableReason == ""
        assert len(notified) >= 1

    def test_complete_voice_op_offloads_denoise_wav_and_catalog_refresh_with_guards(
        self, qcoreapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vienetts_app.ui import controller as controller_module
        from vienetts_app.ui.bg_ops import POOL_INTERACTIVE

        writes: list[Path] = []
        real_write = controller_module.write_wav_file

        def spy_write(audio, path, *args, **kwargs):
            writes.append(Path(path))
            return real_write(audio, path, *args, **kwargs)

        monkeypatch.setattr(controller_module, "write_wav_file", spy_write)

        saved_list: list[str] = []
        saved_calls: list[int] = []

        def spy_saved(_vd):
            saved_calls.append(1)
            return list(saved_list)

        runner = _RecordingPoolRunner(defer=True)
        workers: list[FakeWorker] = []
        controller = AppController(
            data_dir=tmp_path,
            engine_factory=lambda **kw: FakeEngine(**kw),
            worker_factory=lambda e: workers.append(FakeWorker(e)) or workers[-1],
            catalog=fake_catalog,
            saved_names=spy_saved,
            bg_runner=runner,
            audio_probe=lambda: True,
        )
        # 1) Denoise preview completion writes WAV off the GUI thread on POOL_INTERACTIVE.
        controller.denoisePreview("/clip.wav")
        payload = {
            "op": "denoise",
            "audio": np.full(4410, 0.2, dtype=np.float32),
            "sample_rate": 44_100,
        }
        workers[-1].complete_last(dict(payload), "cloning")
        assert writes == []  # zero WAV write on GUI thread
        assert controller.busy is True
        assert controller.previewPath == ""
        assert runner.pools[-1] == POOL_INTERACTIVE

        # Superseding with a second denoise preview drops the stale preview completion.
        controller.denoisePreview("/clip2.wav")
        workers[-1].complete_last(dict(payload), "cloning")
        assert len(runner.jobs) == 2
        runner.run_one(0)  # stale preview finishes first -> dropped & cleaned up
        assert controller.previewPath == ""
        assert controller.busy is True
        assert not writes[0].exists()
        runner.run_one(0)  # newest preview lands
        assert controller.busy is False
        assert Path(controller.previewPath).is_file()

        # 2) Enrollment completion refreshes voices/clones off the GUI thread.
        before_saved = len(saved_calls)
        enrolled: list[str] = []
        controller.addVoice("NewClone", "/ref.wav", False, on_enrolled=enrolled.append)
        saved_list.append("NewClone")
        workers[-1].complete_last({"op": "add", "name": "NewClone"}, "cloning")
        assert len(saved_calls) == before_saved  # zero disk scan on GUI thread
        assert controller.busy is True
        assert enrolled == []
        assert runner.pools[-1] == POOL_INTERACTIVE

        runner.drain()
        assert len(saved_calls) == before_saved + 1
        assert controller.busy is False
        assert enrolled == ["NewClone"]
        assert any(row["id"] == "NewClone" for row in controller.profileClones)

    def test_disk_and_path_probing_properties_cache_and_refresh_asynchronously(
        self, qcoreapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vienetts_app.ui.bg_ops import POOL_INTERACTIVE

        counts = {
            "asr_model": 0,
            "whisper_cli": 0,
            "diar_model": 0,
            "audiocpp": 0,
            "audio_mod": 0,
            "ffmpeg": 0,
            "clones": 0,
        }

        def spy_asr_installed(model_id, data_dir):
            counts["asr_model"] += 1
            return model_id == "tiny"

        def spy_whisper_cli(data_dir=None):
            counts["whisper_cli"] += 1
            return tmp_path / "whisper-cli"

        def spy_diar_installed(model_id, data_dir):
            counts["diar_model"] += 1
            return True

        def spy_audiocpp_installed(data_dir=None):
            counts["audiocpp"] += 1
            return True

        def spy_audio_model_path(model_id, data_dir=None):
            counts["audio_mod"] += 1
            return (
                tmp_path / f"{model_id}.onnx" if model_id == ai_models.SILERO_VAD_MODEL_ID else None
            )

        def spy_ffmpeg_status(data_dir):
            counts["ffmpeg"] += 1
            return _ffmpeg_status(managed=True, downloadable=True)

        class CountingCloneStore:
            def list(self, profile=None):
                counts["clones"] += 1
                return (make_clone("c1", "Clone 1", QWEN_BASE, transcript="hi"),)

        monkeypatch.setattr(ai_models, "is_asr_model_installed", spy_asr_installed)
        monkeypatch.setattr(ai_models, "resolve_whisper_cpp_cli", spy_whisper_cli)
        monkeypatch.setattr(ai_models, "is_diarization_model_installed", spy_diar_installed)
        monkeypatch.setattr(ai_models, "is_audiocpp_installed", spy_audiocpp_installed)
        monkeypatch.setattr(ai_models, "audio_model_path", spy_audio_model_path)
        monkeypatch.setattr(ai_models, "ffmpeg_runtime_status", spy_ffmpeg_status)

        runner = _RecordingPoolRunner(defer=True)
        controller = AppController(
            data_dir=tmp_path,
            bg_runner=runner,
            clone_store_factory=lambda _d: CountingCloneStore(),
            hardware_probe=lambda: HardwareInfo("none", False, None),
        )
        # Switch to Qwen Base so profileClones uses CloneStore.
        assert controller.switchEngineProfile(QWEN_BASE) is True
        runner.jobs.clear()
        runner.pools.clear()

        # Reading every disk/PATH-probing property on GUI thread triggers ZERO inline probes
        # and coalesces sibling reads into one async interactive-pool refresh per domain.
        _ = controller.profileClones
        _ = controller.profileClones
        _ = controller.asrModelInstalled
        _ = controller.whisperCppInstalled
        _ = controller.whisperCppRuntimeVariant
        _ = controller.whisperCppRuntimeNote
        _ = controller.asrSetupHint
        _ = controller.diarizationModelInstalled
        _ = controller.audiocppInstalled
        _ = controller.audiocppRuntimeVariant
        _ = controller.audioModels
        _ = controller.audioModels
        _ = controller.ffmpegRuntimeStatus
        _ = controller.ffmpegRuntimeStatus

        assert all(v == 0 for v in counts.values()), f"GUI-thread disk/PATH probes ran: {counts}"
        assert len(runner.jobs) == 5  # 1 each: clones, asr, diarization, audioModels, ffmpeg
        assert all(p == POOL_INTERACTIVE for p in runner.pools)

        # Drain async refreshes: caches populate and repeated reads do ZERO extra probes.
        runner.drain()
        after_first = dict(counts)
        assert after_first["clones"] == 1
        assert after_first["ffmpeg"] == 1
        assert after_first["audio_mod"] == len(ai_models.AUDIO_MODELS)
        assert after_first["diar_model"] == 1
        assert after_first["audiocpp"] == 1
        assert [r["id"] for r in controller.profileClones] == ["c1"]
        assert controller.whisperCppInstalled is True
        assert controller.asrSetupHint == ""
        assert controller.diarizationModelInstalled is True
        assert controller.audiocppInstalled is True
        assert {r["id"]: r["installed"] for r in controller.audioModels}[
            ai_models.SILERO_VAD_MODEL_ID
        ] is True
        assert controller.ffmpegRuntimeStatus["managed"] is True

        # Repeated reads hit cache only (zero additional disk/PATH probes, zero new jobs).
        for _ in range(5):
            _ = controller.profileClones
            _ = controller.asrModelInstalled
            _ = controller.whisperCppInstalled
            _ = controller.whisperCppRuntimeVariant
            _ = controller.whisperCppRuntimeNote
            _ = controller.asrSetupHint
            _ = controller.diarizationModelInstalled
            _ = controller.audiocppInstalled
            _ = controller.audiocppRuntimeVariant
            _ = controller.audioModels
            _ = controller.ffmpegRuntimeStatus
        assert counts == after_first
        assert runner.jobs == []

    def test_workload_pool_routing_for_downloads_exports_and_interactive_ops(
        self, qcoreapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vienetts_app.core.artifacts import SynthesisArtifact
        from vienetts_app.core.audio import write_wav_file
        from vienetts_app.core.updates import UpdateInfo
        from vienetts_app.ui.bg_ops import POOL_DOWNLOADS, POOL_EXPORTS, POOL_INTERACTIVE

        pin_official_format(tmp_path)
        runner = _RecordingPoolRunner(defer=False)
        model_mgr = _FakeModelManager()
        cuda_mgr = _FakeCudaManager()
        qwen_rt_mgr = FakeQwenRuntimeManager(tmp_path)
        qwen_model_mgrs: dict[str, FakeQwenModelManager] = {}

        def qwen_model_factory(root: Path, key: str) -> FakeQwenModelManager:
            return qwen_model_mgrs.setdefault(key, FakeQwenModelManager(root, key))

        controller = AppController(
            data_dir=tmp_path,
            bg_runner=runner,
            model_manager_factory=lambda _d: model_mgr,
            cuda_runtime_manager_factory=lambda _d: cuda_mgr,
            cuda_driver_probe=lambda: CudaDriverProbe(available=True, cuda_version="12.4"),
            qwen_runtime_manager_factory=lambda _d: qwen_rt_mgr,
            qwen_model_manager_factory=qwen_model_factory,
            hardware_probe=lambda: HardwareInfo("nvidia", True, "12.4"),
            audio_probe=lambda: True,
            update_checker=lambda *_a, **_k: UpdateInfo(
                available=False, current_version="0.3.0", latest_version="0.3.0"
            ),
        )
        # Stub external download/probe functions cleanly.
        monkeypatch.setattr(ai_models, "available_audiocpp_variants", lambda: {"cpu": object()})
        monkeypatch.setattr(ai_models, "available_whisper_cpp_variants", lambda: {"cpu": object()})
        monkeypatch.setattr(ai_models, "is_whisper_cpp_installed", lambda _d=None: True)
        monkeypatch.setattr(ai_models, "is_audiocpp_installed", lambda _d=None: True)
        monkeypatch.setattr(ai_models, "download_asr_model", lambda *_a, **_k: tmp_path / "asr.bin")
        monkeypatch.setattr(
            ai_models, "download_whisper_cpp_runtime", lambda *_a, **_k: tmp_path / "whisper-cli"
        )
        monkeypatch.setattr(
            ai_models, "download_diarization_model", lambda *_a, **_k: tmp_path / "diar.gguf"
        )
        monkeypatch.setattr(
            ai_models, "download_audiocpp_runtime", lambda *_a, **_k: tmp_path / "audiocpp_cli"
        )
        monkeypatch.setattr(
            ai_models, "download_audio_model", lambda *_a, **_k: tmp_path / "silero.onnx"
        )
        monkeypatch.setattr(
            ai_models, "install_ffmpeg_runtime", lambda *_a, **_k: tmp_path / "ffmpeg"
        )
        monkeypatch.setattr(
            ai_models, "ffmpeg_runtime_status", lambda _d: _ffmpeg_status(managed=False)
        )
        monkeypatch.setattr(
            "vienetts_app.core.llm_refine.probe_llm_connection", lambda _cfg: (True, "OK")
        )

        # 1) Interactive ops -> POOL_INTERACTIVE
        runner.pools.clear()
        controller.refreshModelState()
        controller.refreshCudaRuntimeState()
        controller.resolveTorchAvailabilityAsync()
        controller.testLlmConnection()
        txt = tmp_path / "doc.txt"
        txt.write_text("hello", encoding="utf-8")
        controller.importDocument(str(txt))
        assert runner.pools and all(p == POOL_INTERACTIVE for p in runner.pools)

        # 2) Downloads / installs / offline imports -> POOL_DOWNLOADS
        pack_dir = tmp_path / "pack"
        pack_dir.mkdir()
        download_actions = [
            lambda: controller.downloadOfficialModel(),
            lambda: controller.importOfflinePack(str(pack_dir)),
            lambda: controller.installCudaRuntime(),
            lambda: controller.installQwenRuntime(),
            lambda: controller.importQwenRuntimePack(str(pack_dir)),
            lambda: controller.installQwenModel("base"),
            lambda: controller.importQwenModelPack("base", str(pack_dir)),
            lambda: controller.downloadAsrModel(),
            lambda: controller.downloadWhisperCppRuntime(),
            lambda: controller.downloadDiarizationModel(),
            lambda: controller.downloadAudiocppRuntime(),
            lambda: controller.downloadAudioModel(ai_models.SILERO_VAD_MODEL_ID),
            lambda: controller.installFfmpegRuntime(),
        ]
        # Pre-populate ffmpeg cache so installFfmpegRuntime records only the install job.
        _ = controller.ffmpegRuntimeStatus
        for action in download_actions:
            runner.pools.clear()
            action()
            assert POOL_DOWNLOADS in runner.pools, f"expected POOL_DOWNLOADS in {runner.pools}"

        # 3) Exports -> POOL_EXPORTS
        wav = write_wav_file(np.full(4800, 0.2, dtype=np.float32), tmp_path / "art.wav")
        controller._current_artifact = SynthesisArtifact(  # noqa: SLF001
            job_id="9" * 32, path=wav, sample_rate=48_000, samples=4800, duration_ms=100
        )
        runner.pools.clear()
        assert controller.exportWav(str(tmp_path / "out1.wav")) is True
        assert controller.exportAudio(str(tmp_path / "out2.wav")) is True
        assert runner.pools == [POOL_EXPORTS, POOL_EXPORTS]

    def test_qwen_models_dict_list_model_updates_progress_in_place_without_resets(
        self, qcoreapp, tmp_path: Path
    ) -> None:
        from vienetts_app.ui.list_models import DictListModel

        pin_official_format(tmp_path)
        harness = ProfileHarness(tmp_path)
        controller = harness.controller
        model = controller.qwenModelsModel
        assert isinstance(model, DictListModel)
        role_ids = {bytes(n).decode(): r for r, n in model.roleNames().items()}
        assert "index" not in role_ids
        assert model.rows() == list(controller.qwenModels)
        assert set(controller.qwenModels[0].keys()).issubset(set(role_ids.keys()))

        controller.refreshQwenState()
        assert model.rows() == list(controller.qwenModels)

        events: list[tuple] = []
        role_names = {r: n for n, r in role_ids.items()}
        model.dataChanged.connect(
            lambda tl, br, roles: events.append(
                ("changed", tl.row(), br.row(), sorted(role_names[r] for r in roles))
            )
        )
        model.rowsInserted.connect(lambda _p, a, b: events.append(("inserted", a, b)))
        model.rowsRemoved.connect(lambda _p, a, b: events.append(("removed", a, b)))
        model.modelReset.connect(lambda: events.append(("reset",)))

        generation = controller._qwen_generation  # noqa: SLF001
        # Initial download tick: structural change (state/busy/progress) -> in-place dataChanged.
        controller._on_qwen_status_signal(  # noqa: SLF001
            (
                generation,
                "model",
                "base",
                QwenModelStatus(
                    state="downloading", installed_bytes=100, required_bytes=4000, progress=0.025
                ),
            )
        )
        assert not any(e[0] in ("reset", "inserted", "removed") for e in events)
        assert len(events) == 1
        assert events[0][0] == "changed"
        base_row = next(i for i, r in enumerate(model.rows()) if r["key"] == "base")
        assert events[0][1] == base_row

        # Next 250 ms progress tick: ONLY installedBytes/progress/modelData change (no reset).
        events.clear()
        controller._qwen_models_emit_after = 0.0  # noqa: SLF001
        controller._on_qwen_status_signal(  # noqa: SLF001
            (
                generation,
                "model",
                "base",
                QwenModelStatus(
                    state="downloading", installed_bytes=2000, required_bytes=4000, progress=0.5
                ),
            )
        )
        assert events == [
            ("changed", base_row, base_row, ["installedBytes", "modelData", "progress"])
        ]
        assert model.get(base_row)["progress"] == pytest.approx(0.5)
        assert model.get(base_row)["installedBytes"] == 2000

        # Switching profile updates isActive in place without resetting rows.
        events.clear()
        assert controller.switchEngineProfile(QWEN_BASE) is True
        assert not any(e[0] in ("reset", "inserted", "removed") for e in events)
        assert model.get(base_row)["isActive"] is True
        assert model.rows() == list(controller.qwenModels)


class TestVieneu386ControllerFeatures:
    """AppController wiring for v3 Nano, featured/alias voices, and phoneme_dict."""

    def test_switch_to_vieneu_nano_profile_and_catalog(
        self, qcoreapp: Any, tmp_path: Path
    ) -> None:
        from vienetts_app.core.engine_profiles import VIENEU, VIENEU_NANO

        built_kwargs: list[dict[str, Any]] = []

        class RecordingEngine:
            is_initialized = False

            def __init__(self, **kw: Any) -> None:
                built_kwargs.append(dict(kw))
                self.phoneme_updates: list[dict[str, str]] = []

            def set_phoneme_dict(self, mapping: dict[str, str]) -> None:
                self.phoneme_updates.append(dict(mapping))

            def close(self) -> None:
                pass

        controller = AppController(
            data_dir=tmp_path,
            engine_factory=RecordingEngine,
            worker_factory=lambda eng, providers=None: FakeWorker(eng),
            bg_runner=run_sync,
            audio_probe=lambda: True,
        )
        # Turbo default catalog: 25 presets with 10 featured picks.
        turbo_rows = [v for g in controller.voices for v in g["voices"]]
        assert len(turbo_rows) == 25
        assert sum(1 for v in turbo_rows if v.get("featured")) == 10
        assert controller.engineProfileIsNano is False
        assert controller.engineProfileIsQwen is False

        assert controller.switchEngineProfile(VIENEU_NANO) is True
        assert controller.engineProfile == VIENEU_NANO
        assert controller.engineProfileIsNano is True
        assert controller.engineProfileIsQwen is False
        assert controller.engineDevice == "cpu"
        assert controller.profileReady is True

        # Nano catalog switches to the 11 Nano presets (no featured flags).
        nano_rows = [v for g in controller.voices for v in g["voices"]]
        assert len(nano_rows) == 11
        assert all(not v.get("featured") for v in nano_rows)

        # Submitting builds TTSEngine with mode="v3nano" and a VIENEU_NANO context.
        ctx = controller.submission_context_for("Minh Quân")
        assert ctx is not None
        assert ctx.profile == VIENEU_NANO
        assert ctx.generation.temperature is None

        engine = controller._build_vieneu_engine()  # noqa: SLF001
        assert built_kwargs[-1]["mode"] == "v3nano"
        providers = controller._providers_for(engine)  # noqa: SLF001
        assert providers is not None
        assert providers.provider_for(ctx).profile == VIENEU_NANO

        # Switching back to Turbo restores the 25-voice catalog.
        assert controller.switchEngineProfile(VIENEU) is True
        assert controller.engineProfileIsNano is False
        assert len([v for g in controller.voices for v in g["voices"]]) == 25

    def test_alias_resolution_and_phoneme_dict_crud(self, qcoreapp: Any, tmp_path: Path) -> None:
        write_settings_file(tmp_path, default_voice="Minh Quân")
        phoneme_updates: list[dict[str, str]] = []

        class LiveEngine:
            def set_phoneme_dict(self, mapping: dict[str, str]) -> None:
                phoneme_updates.append(dict(mapping))

            def close(self) -> None:
                pass

        controller = AppController(
            data_dir=tmp_path,
            engine_factory=lambda **kw: LiveEngine(),
            worker_factory=lambda eng, providers=None: FakeWorker(eng),
            bg_runner=run_sync,
            audio_probe=lambda: True,
        )
        # Renamed preset alias resolves transparently to canonical name.
        assert controller.defaultVoice == "Hải Đăng"
        ctx_alias = controller.submission_context_for("Minh Quân Pro")
        assert ctx_alias is not None and ctx_alias.voice_id == "Hải Đăng"

        # Seed a live engine so we verify in-place phoneme_dict updates.
        controller._engine = LiveEngine()  # noqa: SLF001
        changed: list[int] = []
        controller.phonemeDictChanged.connect(lambda: changed.append(controller.phonemeDictCount))

        assert controller.setPhonemeEntry("", "bad") is False
        assert controller.setPhonemeEntry("NVIDIA", "  ") is False
        assert controller.setPhonemeEntry("NVIDIA", "ɛn vˈiː dˈiː ə") is True
        assert controller.setPhonemeEntry("API", "eɪ piː aɪ") is True
        assert controller.phonemeDictCount == 2
        assert controller.phonemeDict == [
            {"word": "API", "phonemes": "eɪ piː aɪ"},
            {"word": "NVIDIA", "phonemes": "ɛn vˈiː dˈiː ə"},
        ]
        assert phoneme_updates[-1] == {"API": "eɪ piː aɪ", "NVIDIA": "ɛn vˈiː dˈiː ə"}

        # Submission context snapshots the dictionary into GenerationSettings.
        ctx = controller.submission_context_for("Hải Đăng")
        assert ctx is not None
        assert dict(ctx.generation.phoneme_dict) == {
            "API": "eɪ piː aɪ",
            "NVIDIA": "ɛn vˈiː dˈiː ə",
        }

        assert controller.removePhonemeEntry("API") is True
        assert controller.phonemeDictCount == 1
        assert controller.removePhonemeEntry("missing") is False
        assert controller.clearPhonemeDict() is True
        assert controller.phonemeDictCount == 0
        assert changed == [1, 2, 1, 0]
