"""TTSEngine: lazy single-instance ownership, SDK wrappers, error propagation."""

import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import vienetts_app.core.engine as engine_module
from vienetts_app.core.engine import (
    MODELS_MISSING_MARKER,
    EngineProviderError,
    EngineProviders,
    ModelsMissingError,
    TTSEngine,
    TTSEngineError,
    VieNeuProvider,
    is_models_missing,
    preset_voices,
    saved_voice_names,
    split_text_for_streaming,
)
from vienetts_app.core.engine_profiles import QWEN_BASE, QWEN_CUSTOM, VIENEU
from vienetts_app.core.models import VoiceOp
from vienetts_app.core.synthesis_context import context_for


def silent(samples: int = 48_000) -> np.ndarray:
    return np.zeros(samples, dtype=np.float32)


class FakeVieneu:
    """Fake of the confirmed SDK surface (docs/spike-report.md §0)."""

    instances: list["FakeVieneu"] = []

    def __init__(self, **kwargs: Any) -> None:
        self.init_kwargs = kwargs
        self.backend = "onnx"
        self.sample_rate = 48_000
        self.closed = False
        self.calls: list[tuple[str, dict[str, Any]]] = []
        # Mirrors vieneu 3.3.0 V3TurboVieNeuTTS._preset_voices (dict name →
        # {"description","gender","style","speaker_emb","codes"}).
        self._preset_voices: dict[str, dict[str, Any]] = {
            "Adam": {
                "description": "Nam · Bắc · Phong cách tin tức",
                "gender": "male",
                "style": "tin_tuc",
                "speaker_emb": np.zeros(4, dtype=np.float32),
                "codes": np.zeros(2, dtype=np.int64),
            }
        }
        self.saved_to: list[str] = []
        FakeVieneu.instances.append(self)

    def infer(
        self,
        text,
        voice=None,
        ref_audio=None,
        temperature=None,
        top_k=None,
        show_progress=True,
        **kw,
    ) -> np.ndarray:
        self.calls.append(
            (
                "infer",
                {
                    "text": text,
                    "voice": voice,
                    "ref_audio": ref_audio,
                    "temperature": temperature,
                    "show_progress": show_progress,
                },
            )
        )
        return silent(2400)

    def infer_stream(self, text, voice=None, **kw) -> Iterator[np.ndarray]:
        self.calls.append(("infer_stream", {"text": text, "voice": voice}))
        yield silent(15360)
        yield silent(23040)

    def infer_batch(self, texts, voice=None, **kw) -> list[np.ndarray]:
        self.calls.append(("infer_batch", {"texts": list(texts), "voice": voice}))
        return [silent(1000) for _ in texts]

    def list_preset_voices(self) -> list[tuple[str, str]]:
        return [("Label — Nam · Bắc", "Adam")]

    def add_voice(self, name, ref_audio, *, denoise=True, save=False, **kw) -> str:
        self.calls.append(("add_voice", {"name": name, "denoise": denoise, "save": save}))
        return name

    def remove_voice(self, name, *, save=False, **kw) -> None:
        self.calls.append(("remove_voice", {"name": name, "save": save}))

    def denoise(self, ref_audio, out_path=None, max_seconds=None):
        self.calls.append(("denoise", {"ref_audio": ref_audio}))
        return silent(44100), 44_100

    def save(self, audio, output_path) -> None:
        self.calls.append(("save", {"samples": len(audio), "path": str(output_path)}))

    def save_voices(self, path=None) -> str:
        # Mirrors vieneu 3.3.0: writes the current voices as JSON to `path`.
        self.calls.append(("save_voices", {"path": str(path)}))
        self.saved_to.append(str(path))
        Path(path).write_text(
            json.dumps(
                {
                    "meta": {"note": "fake"},
                    "default_voice": "Adam",
                    "presets": {
                        n: {
                            "description": v.get("description", ""),
                            "gender": v.get("gender", ""),
                            "style": v.get("style", ""),
                            "speaker_emb": v.get("speaker_emb").tolist()
                            if v.get("speaker_emb") is not None
                            else None,
                            "codes": v.get("codes").tolist()
                            if v.get("codes") is not None
                            else None,
                        }
                        for n, v in self._preset_voices.items()
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return str(path)

    def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _reset_instances():
    FakeVieneu.instances = []
    yield
    FakeVieneu.instances = []


def make_engine(**kwargs: Any) -> TTSEngine:
    if "factory" not in kwargs:
        kwargs["factory"] = lambda **kw: FakeVieneu(**kw)
    return TTSEngine(**kwargs)


class TestLazyInit:
    def test_init_contract(self) -> None:
        engine = make_engine()
        assert engine.is_initialized is False
        assert FakeVieneu.instances == []
        engine.infer("Xin chào")
        assert engine.is_initialized is True
        assert len(FakeVieneu.instances) == 1
        engine.infer("a")
        engine.infer_batch(["a", "b"])
        list(engine.infer_stream("c"))
        engine.initialize()
        assert len(FakeVieneu.instances) == 1

        FakeVieneu.instances.clear()

        engine = make_engine(backend="onnx", precision="int8")
        engine.infer("hi")
        assert FakeVieneu.instances[0].init_kwargs == {"backend": "onnx", "precision": "int8"}

        # "auto" resolves in-app at first init (no managed runtime → onnx);
        # the SDK never auto-picks a backend on its own.
        engine = make_engine(threads=4, max_batch_size=8)
        engine.initialize()
        assert FakeVieneu.instances[-1].init_kwargs == {
            "backend": "onnx",
            "precision": "int8",
            "threads": 4,
            "max_batch_size": 8,
        }
        with pytest.raises(ValueError, match="threads"):
            TTSEngine(threads=-1)
        with pytest.raises(ValueError, match="max_batch_size"):
            TTSEngine(max_batch_size=0)

        FakeVieneu.instances.clear()

        engine = make_engine(model_repo="someone/vieneu-tts-custom")
        engine.initialize()
        assert FakeVieneu.instances[0].init_kwargs["backbone_repo"] == "someone/vieneu-tts-custom"

        engine_default = make_engine()
        engine_default.initialize()
        assert "backbone_repo" not in FakeVieneu.instances[-1].init_kwargs

        engine_empty = make_engine(model_repo="")
        engine_empty.initialize()
        assert "backbone_repo" not in FakeVieneu.instances[-1].init_kwargs

        for bad in ("   ", "no-slash"):
            with pytest.raises(ValueError, match="model_repo"):
                TTSEngine(model_repo=bad)
        with pytest.raises(TypeError, match="model_repo"):
            TTSEngine(model_repo=5)  # type: ignore[arg-type]

    def test_sample_rate_and_close(self) -> None:
        engine = make_engine()
        with pytest.raises(TTSEngineError, match="not initialized"):
            _ = engine.sample_rate
        engine.infer("hi")
        assert engine.sample_rate == 48_000

        FakeVieneu.instances.clear()

        engine = make_engine()
        engine.infer("hi")
        first = FakeVieneu.instances[0]
        engine.close()
        assert first.closed is True
        assert engine.is_initialized is False
        engine.infer("hi again")
        assert len(FakeVieneu.instances) == 2


class TestWarmTextPipeline:
    """Prewarm normalization + G2P so the first job skips their cold start."""

    def test_is_a_no_op_before_the_model_loads(self, monkeypatch) -> None:
        calls: list[str] = []
        monkeypatch.setattr(engine_module, "_warm_sdk_text_pipeline", calls.append)
        engine = make_engine()
        engine.warm_text_pipeline()
        assert calls == []
        assert FakeVieneu.instances == [], "warming text must never load the model"

    def test_runs_the_sdk_text_path_once_initialized(self, monkeypatch) -> None:
        calls: list[str] = []
        monkeypatch.setattr(engine_module, "_warm_sdk_text_pipeline", calls.append)
        engine = make_engine()
        engine.initialize()
        engine.warm_text_pipeline()
        assert calls == [engine_module.WARM_TEXT_PHRASE]

    def test_the_real_sdk_seam_loads_the_normalizer_and_g2p(self) -> None:
        phonemize_text = pytest.importorskip("vieneu_utils.phonemize_text")
        phonemes = engine_module._warm_sdk_text_pipeline(engine_module.WARM_TEXT_PHRASE)
        assert phonemes and all(isinstance(p, str) and p for p in phonemes)
        assert phonemize_text._normalizer is not None
        assert phonemize_text._pipeline is not None


class TestWrappers:
    def test_infer_kwargs_contract(self) -> None:
        engine = make_engine()
        audio = engine.infer("Xin chào", voice="Adam")
        assert audio.dtype == np.float32 and len(audio) == 2400
        op, kwargs = FakeVieneu.instances[0].calls[0]
        assert op == "infer"
        assert kwargs["voice"] == "Adam"
        assert kwargs["show_progress"] is False

        FakeVieneu.instances.clear()

        engine = make_engine()
        engine.infer("hi", temperature=0.7, top_k=25)
        kwargs = FakeVieneu.instances[0].calls[0][1]
        assert kwargs["temperature"] == 0.7

        engine = make_engine()
        engine.infer("hi")
        assert FakeVieneu.instances[-1].calls[0][1]["temperature"] is None

    def test_infer_stream_and_sdk_delegation(self, tmp_path) -> None:
        engine = make_engine()
        text = "Câu ngắn không cần chia đoạn"
        chunks = list(engine.infer_stream(text, voice="Adam"))
        assert [len(c) for c in chunks] == [15360, 23040]
        assert all(c.dtype == np.float32 for c in chunks)
        # A single unsegmented text through infer_stream_chunked is equivalent:
        # same chunk shapes over the same one-call SDK surface (full text, voice
        # forwarded, no accidental sampling overrides).
        via_chunked = list(engine.infer_stream_chunked(text, voice="Adam"))
        assert [c.shape for c in via_chunked] == [c.shape for c in chunks]
        assert FakeVieneu.instances[0].calls[0] == (
            "infer_stream",
            {"text": text, "voice": "Adam"},
        )

        FakeVieneu.instances.clear()

        engine = make_engine()
        assert engine.list_voices() == [("Label — Nam · Bắc", "Adam")]

        wav, sr = engine.denoise("/tmp/clip.wav")
        assert sr == 44_100 and wav.dtype == np.float32

        assert engine.add_voice("my", "/tmp/ref.wav", denoise=False, save=True) == "my"
        add_kwargs = next(kw for _, kw in FakeVieneu.instances[-1].calls if kw.get("name") == "my")
        assert add_kwargs == {"name": "my", "denoise": False, "save": True}

        engine.save(silent(100), tmp_path / "o.wav")
        kwargs = FakeVieneu.instances[-1].calls[-1][1]
        assert kwargs["samples"] == 100
        assert kwargs["path"].endswith("o.wav")


class TestErrorPropagation:
    def test_torch_missing_contract(self, monkeypatch) -> None:
        # Regression guard for the existing torch ModuleNotFoundError policy:
        # actionable GPU/onnx advice, but NOT classified as models-missing.
        def factory(**kw: Any):
            raise ModuleNotFoundError("No module named 'torch'")

        engine = TTSEngine(factory=factory, backend="torch")
        with pytest.raises(TTSEngineError, match="onnx|gpu") as excinfo:
            engine.infer("hi")
        assert not isinstance(excinfo.value, ModelsMissingError)

        FakeVieneu.instances.clear()

        # In a packaged (frozen) build there is no pip and no venv: the GPU
        # extra advice is a lie. The message must point at the CPU download
        # or driver update instead.
        def factory(**kw: Any):
            raise ModuleNotFoundError("No module named 'torch'")

        monkeypatch.setattr(sys, "frozen", True, raising=False)
        engine = TTSEngine(factory=factory, backend="torch")
        with pytest.raises(TTSEngineError, match="CPU|driver") as excinfo:
            engine.infer("hi")
        assert "pip install" not in str(excinfo.value)

    def test_sdk_errors_and_backend_attr(self) -> None:
        class Boom(FakeVieneu):
            def infer(self, text, **kw):
                raise ValueError("Voice 'Nope' not found. Available: ['Adam']")

        engine = TTSEngine(factory=lambda **kw: Boom(**kw))
        with pytest.raises(TTSEngineError, match="Nope") as excinfo:
            engine.infer("hi", voice="Nope")
        assert isinstance(excinfo.value.__cause__, ValueError)

        FakeVieneu.instances.clear()

        engine = make_engine()
        engine.infer("hi")
        assert engine.backend == "onnx"


class TestWindowedStdio:
    """PyInstaller console=False starts with sys.stdout/stderr=None (pythonw).

    tqdm (via huggingface_hub downloads) then dies with
    ``'NoneType' object has no attribute 'write'``, surfaced as
    ``Engine initialization failed`` on first synthesis. _ensure() must
    restore stdio before touching the factory.
    """

    def test_engine_init_survives_none_stdio(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import sys

        from tqdm import tqdm

        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)

        def tqdm_factory(**kw: Any) -> FakeVieneu:
            for _ in tqdm(range(2), desc="windowed-probe"):
                pass
            return FakeVieneu(**kw)

        TTSEngine(factory=tqdm_factory).initialize()
        assert sys.stdout is not None and hasattr(sys.stdout, "write")
        assert sys.stderr is not None and hasattr(sys.stderr, "write")
        # The restored streams must be UTF-8 capable: progress banners carry
        # Vietnamese text and bare ASCII encoding would raise here.
        sys.stdout.write("████ 100% Tiếng Việt\n")
        sys.stderr.write("████ 100% Tiếng Việt\n")
        sys.stdout.flush()
        sys.stderr.flush()
        sys.stdout.close()
        sys.stderr.close()


class TestModelsMissingClassification:
    """_ensure() classifies weights-missing factory failures (FR-4.6c core).

    Exception shapes verified against vieneu 3.3.0 + huggingface_hub 1.28.0
    (live repro: empty HF_HOME + HF_HUB_OFFLINE=1 through the real Vieneu(...)
    factory): OnnxV3LiteEngine._fetch() → hf_hub_download() raises
    ``huggingface_hub.errors.LocalEntryNotFoundError``, whose MRO is
    LocalEntryNotFoundError → FileNotFoundError → OSError.
    """

    def test_missing_model_error_shapes(self) -> None:
        # The REAL offline/missing-cache shape: LocalEntryNotFoundError is a
        # FileNotFoundError/OSError subclass raised by hf_hub_download.
        # (Import the errors MODULE: huggingface_hub's lazy package loader
        # only exposes `errors` as an attribute after an explicit import.)
        errors = pytest.importorskip("huggingface_hub.errors")
        real_exc = errors.LocalEntryNotFoundError(
            "Cannot find the requested files in the disk cache and outgoing traffic "
            "has been disabled."
        )

        def factory(**kw: Any):
            raise real_exc

        engine = TTSEngine(factory=factory)
        with pytest.raises(ModelsMissingError) as excinfo:
            engine.infer("hi")
        text = str(excinfo.value)
        assert MODELS_MISSING_MARKER in text
        assert "scripts/fetch_models.py" in text

        FakeVieneu.instances.clear()

        def factory(**kw: Any):
            raise FileNotFoundError(
                "[Errno 2] No such file or directory: "
                "'/home/user/.cache/huggingface/hub/models--pnnbao-ump--VieNeu-TTS-v3-Turbo/"
                "snapshots/abc/onnx_int8/vieneu_prefill.onnx'"
            )

        engine = TTSEngine(factory=factory)
        with pytest.raises(ModelsMissingError, match="fetch_models") as excinfo:
            engine.list_voices()
        assert MODELS_MISSING_MARKER in str(excinfo.value)

        FakeVieneu.instances.clear()

        # OfflineModeIsEnabled subclasses ConnectionError (an OSError), NOT
        # FileNotFoundError — verified in huggingface_hub/errors.py; when the
        # SDK surfaces it (local_files_only path), it is still weights-missing.
        errors = pytest.importorskip("huggingface_hub.errors")
        offline = errors.OfflineModeIsEnabled(
            "Cannot access file since 'local_files_only=True' as been set."
        )

        def factory(**kw: Any):
            raise offline

        engine = TTSEngine(factory=factory)
        with pytest.raises(ModelsMissingError) as excinfo:
            list(engine.infer_stream("hi"))
        assert MODELS_MISSING_MARKER in str(excinfo.value)

    def test_unclassified_and_named_errors(self) -> None:
        def factory(**kw: Any):
            raise RuntimeError("kaboom")

        engine = TTSEngine(factory=factory)
        with pytest.raises(TTSEngineError) as excinfo:
            engine.infer("hi")
        assert not isinstance(excinfo.value, ModelsMissingError)
        assert "kaboom" in str(excinfo.value)

        FakeVieneu.instances.clear()

        # With a custom repo configured, the actionable message must name it —
        # otherwise the user is told to fetch the official bundle they're not using.
        errors = pytest.importorskip("huggingface_hub.errors")

        def factory(**kw: Any):
            raise errors.LocalEntryNotFoundError("cache miss")

        engine = TTSEngine(factory=factory, model_repo="someone/vieneu-tts-custom")
        with pytest.raises(ModelsMissingError) as excinfo:
            engine.infer("hi")
        assert "someone/vieneu-tts-custom" in str(excinfo.value)

        FakeVieneu.instances.clear()

        # infer_stream routes through _ensure(), so a models-missing raise
        # during synthesis also classifies correctly.
        def factory(**kw: Any):
            raise FileNotFoundError("No such file or directory: 'hf-cache/snapshots/x.onnx'")

        engine = TTSEngine(factory=factory)
        with pytest.raises(ModelsMissingError):
            next(engine.infer_stream("hi"))

    def test_classification_helpers_and_frozen(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Worker catch path keeps working: it catches TTSEngineError.
        assert issubclass(ModelsMissingError, TTSEngineError)

        err = ModelsMissingError(f"{MODELS_MISSING_MARKER}: run scripts/fetch_models.py")
        assert is_models_missing(str(err)) is True
        generic = TTSEngineError("Engine initialization failed: kaboom")
        assert is_models_missing(str(generic)) is False
        assert is_models_missing("") is False

        FakeVieneu.instances.clear()

        import sys

        from vienetts_app.core.engine import _models_missing_message

        monkeypatch.setattr(sys, "frozen", True, raising=False)
        msg = _models_missing_message(FileNotFoundError("no weights"))
        assert "python scripts/fetch_models.py" not in msg
        assert "setup screen or import an offline pack" in msg


class TestDefaultFactoryCodecDir:
    def test_default_factory_injects_codec_dir(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import vieneu
        import vieneu._v3_turbo_engine.onnx_runtime_lite as onnx_lite

        from vienetts_app.core.engine import _default_factory

        captured_kwargs: dict[str, Any] = {}

        def fake_onnx_init(self: Any, *a: Any, **kw: Any) -> None:
            captured_kwargs.update(kw)

        monkeypatch.setattr(onnx_lite.OnnxV3LiteEngine, "__init__", fake_onnx_init)

        def fake_vieneu(**kw: Any) -> Any:
            onnx_lite.OnnxV3LiteEngine(
                checkpoint_path=kw.get("backbone_repo", "dummy"),
                onnx_dir=kw.get("onnx_dir"),
            )
            return "fake_tts"

        monkeypatch.setattr(vieneu, "Vieneu", fake_vieneu)

        result = _default_factory(
            backend="onnx",
            onnx_dir="/path/to/onnx",
            codec_dir="/path/to/codec",
        )
        assert result == "fake_tts"
        assert captured_kwargs.get("codec_dir") == "/path/to/codec"


def write_asset(path: Path, presets: dict[str, Any], default_voice: str = "Adam") -> Path:
    payload = {
        "meta": {"note": "test asset", "count": len(presets)},
        "default_voice": default_voice,
        "presets": presets,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


class TestPresetVoicesCatalog:
    """Module-level preset_voices(): catalog WITHOUT initializing any model."""

    def test_asset_parsing(self, tmp_path: Path) -> None:
        asset = write_asset(
            tmp_path / "voices.json",
            {
                "Minh Đức": {
                    "description": "Nam · Bắc · Phong cách tin tức",
                    "gender": "male",
                    "style": "tin_tuc",
                    "speaker_emb": [0.1, 0.2],
                    "codes": [1, 2, 3],
                }
            },
        )
        catalog = preset_voices(asset)
        assert catalog == [
            {
                "name": "Minh Đức",
                "description": "Nam · Bắc · Phong cách tin tức",
                "gender": "male",
                "style": "tin_tuc",
            }
        ]

        asset = write_asset(tmp_path / "bare.json", {"Bare": {"description": "d"}})
        entry = preset_voices(asset)[0]
        assert entry == {"name": "Bare", "description": "d", "gender": "", "style": ""}

        # Any unusable asset — absent file, unparseable JSON, non-dict payload —
        # degrades to an empty catalog instead of raising.
        assert preset_voices(tmp_path / "nope.json") == []

        bad = tmp_path / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        assert preset_voices(bad) == []

        odd = tmp_path / "odd.json"
        odd.write_text(json.dumps([1, 2]), encoding="utf-8")
        assert preset_voices(odd) == []

    def test_default_asset_and_caching(self, tmp_path: Path) -> None:
        # The real vieneu 3.3.0 asset ships 20 curated presets; reading it must
        # stay model-free (no Vieneu() call, just JSON).
        import vieneu

        catalog = preset_voices()
        expected = Path(vieneu.__file__).parent / "assets" / "voices_v3_turbo.json"
        assert expected.is_file()
        assert catalog[0].keys() == {"name", "description", "gender", "style"}

        # Startup parses the 132 KB asset twice (catalog build + clone-name
        # filter); the (path, mtime, size)-keyed cache must serve the second
        # read and re-parse only when the file actually changes.
        from vienetts_app.core import engine as engine_mod

        asset = write_asset(tmp_path / "voices.json", {"A": {"description": "one"}})
        assert [e["name"] for e in preset_voices(asset)] == ["A"]
        engine_mod._cached_presets.cache_clear()
        misses = engine_mod._cached_presets.cache_info().misses
        preset_voices(asset)  # repopulates the cache after the clear
        assert engine_mod._cached_presets.cache_info().misses == misses + 1
        preset_voices(asset)  # identical file → served from cache
        assert engine_mod._cached_presets.cache_info().misses == misses + 1

        write_asset(asset, {"B": {"description": "two"}, "C": {"description": "x"}})
        assert [e["name"] for e in preset_voices(asset)] == ["B", "C"]


class TestVoicesDirMergeBack:
    """_ensure() re-injects persisted cloned voices into tts._preset_voices."""

    def _persisted(self, tmp_path: Path, presets: dict[str, Any]) -> Path:
        voices_dir = tmp_path / "voices"
        voices_dir.mkdir(exist_ok=True)
        write_asset(voices_dir / "voices.json", presets)
        return voices_dir

    def test_merge_injects_clones(self, tmp_path: Path) -> None:
        voices_dir = self._persisted(
            tmp_path,
            {
                "MyClone": {
                    "description": "",
                    "gender": "",
                    "style": "",
                    "speaker_emb": [0.5, -0.5],
                    "codes": [7, 8],
                }
            },
        )
        engine = make_engine(voices_dir=voices_dir)
        engine.infer("hi")  # triggers _ensure()
        tts = FakeVieneu.instances[0]
        assert "MyClone" in tts._preset_voices
        injected = tts._preset_voices["MyClone"]
        assert injected["speaker_emb"].dtype == np.float32
        assert injected["speaker_emb"].tolist() == [0.5, -0.5]
        assert injected["codes"].dtype == np.int64
        assert injected["codes"].tolist() == [7, 8]

        FakeVieneu.instances.clear()

        # "Adam" is already in the fake's presets — persisted entry must NOT
        # clobber the live SDK entry.
        voices_dir = self._persisted(
            tmp_path,
            {
                "Adam": {
                    "description": "evil override",
                    "speaker_emb": [9.9],
                    "codes": [1],
                }
            },
        )
        engine = make_engine(voices_dir=voices_dir)
        engine.infer("hi")
        assert FakeVieneu.instances[0]._preset_voices["Adam"]["description"] != "evil override"

        FakeVieneu.instances.clear()

        voices_dir = self._persisted(tmp_path, {"NoEmb": {"description": "x"}})
        engine = make_engine(voices_dir=voices_dir)
        engine.infer("hi")
        injected = FakeVieneu.instances[0]._preset_voices["NoEmb"]
        assert injected["speaker_emb"] is None
        assert injected["codes"] is None

        corrupt_dir = tmp_path / "corrupt"
        corrupt_dir.mkdir(exist_ok=True)
        (corrupt_dir / "voices.json").write_text("][ broken", encoding="utf-8")
        engine_corrupt = make_engine(voices_dir=corrupt_dir)
        audio = engine_corrupt.infer("hi")
        assert len(audio) == 2400

    def test_merge_skips_and_first_only(self, tmp_path: Path) -> None:
        engine = make_engine(voices_dir=tmp_path / "missing_voices")
        engine.infer("hi")
        assert len(FakeVieneu.instances[0]._preset_voices) == 1
        engine_none = make_engine()
        engine_none.infer("hi")
        assert len(FakeVieneu.instances[-1]._preset_voices) == 1

        FakeVieneu.instances.clear()

        voices_dir = self._persisted(tmp_path, {"Clone1": {"speaker_emb": [0.1]}})
        engine = make_engine(voices_dir=voices_dir)
        engine.infer("hi")
        engine.close()
        engine.infer("again")
        second = FakeVieneu.instances[1]
        assert "Clone1" in second._preset_voices  # re-merged on re-init


class TestPersistVoices:
    def test_persist_voices_contract(self, tmp_path: Path) -> None:
        engine = make_engine(voices_dir=tmp_path / "voices")
        with pytest.raises(TTSEngineError, match="not initialized"):
            engine.persist_voices()
        engine_no_dir = make_engine()
        engine_no_dir.infer("hi")
        with pytest.raises(TTSEngineError, match="voices_dir"):
            engine_no_dir.persist_voices()

        FakeVieneu.instances.clear()

        voices_dir = tmp_path / "voices"  # deliberately NOT created yet
        engine = make_engine(voices_dir=voices_dir)
        engine.infer("hi")
        path = engine.persist_voices()
        assert path == voices_dir / "voices.json"
        assert path.is_file()
        tts = FakeVieneu.instances[0]
        op, kwargs = tts.calls[-1]
        assert op == "save_voices"
        # The SDK writes a TEMP file; the rename makes the live path atomic
        # (a crash mid-write must never truncate voices.json and wipe the
        # cloned voices).
        assert kwargs["path"] == str(voices_dir / "voices.json.tmp")
        assert not (voices_dir / "voices.json.tmp").exists()

        FakeVieneu.instances.clear()

        voices_dir = tmp_path / "voices"
        voices_dir.mkdir(exist_ok=True)
        (voices_dir / "voices.json").write_text('{"meta": {"note": "old"}}')
        engine = make_engine(voices_dir=voices_dir)
        engine.infer("hi")
        tts = FakeVieneu.instances[0]
        original = tts.save_voices

        def explode(path=None):
            original(path)
            raise RuntimeError("disk full")

        tts.save_voices = explode
        with pytest.raises(TTSEngineError, match="persist_voices failed"):
            engine.persist_voices()
        assert (voices_dir / "voices.json").read_text() == '{"meta": {"note": "old"}}'
        assert not (voices_dir / "voices.json.tmp").exists()


class TestSavedVoiceNames:
    def test_saved_voice_names_contract(self, tmp_path: Path) -> None:
        asset = write_asset(
            tmp_path / "asset.json",
            {"Adam": {"description": "preset"}, "Minh Đức": {"description": "preset2"}},
        )
        voices_dir = tmp_path / "voices"
        voices_dir.mkdir(exist_ok=True)
        write_asset(
            voices_dir / "voices.json",
            {
                "Adam": {"description": "also a preset"},
                "MyClone": {"description": "", "speaker_emb": [0.1]},
            },
        )
        names = saved_voice_names(voices_dir, asset_path=asset)
        assert names == ["MyClone"]

        assert saved_voice_names(tmp_path / "nope") == []

        voices_dir = tmp_path / "voices"
        voices_dir.mkdir(exist_ok=True)
        (voices_dir / "voices.json").write_text("~~~", encoding="utf-8")
        assert saved_voice_names(voices_dir) == []

        voices_dir = tmp_path / "voices"
        voices_dir.mkdir(exist_ok=True)
        write_asset(
            voices_dir / "voices.json",
            {"Zeta": {}, "Alpha": {}, "Mid": {}},
        )
        assert saved_voice_names(voices_dir) == ["Zeta", "Alpha", "Mid"]


def _sentence(prefix: str, width: int) -> str:
    """A deterministic sentence of exactly ``width`` chars ending in a period."""
    body = prefix + "a" * max(0, width - len(prefix) - 1)
    return body[: width - 1] + "."


class TestSplitTextForStreaming:
    """Pure segmentation helper for chunked stream dispatch (FR-4.6d)."""

    def test_segmentation_basics(self) -> None:
        text = "Xin chào Việt Nam!"
        assert split_text_for_streaming(text) == [text]
        assert split_text_for_streaming("") == []
        assert split_text_for_streaming("   \n\t \u00a0 ") == []
        with pytest.raises(ValueError):
            split_text_for_streaming("abc", max_chars=0)

        s1 = _sentence("First", 60)
        s2 = _sentence("Second", 60)
        s3 = _sentence("Third", 60)
        segments = split_text_for_streaming(f"{s1} {s2} {s3}", max_chars=140)
        assert segments == [f"{s1} {s2}", s3]

        text10 = " ".join(_sentence(f"S{i}", 50) for i in range(10))
        for segment in split_text_for_streaming(text10, max_chars=120):
            assert len(segment) <= 120

        sentences = [
            "Hà Nội là thủ đô của Việt Nam.",
            "Sài Gòn sầm uất về đêm!",
            "Mai trời mưa nhé?",
            "Ông lão câu cá bên sông hồng…",
        ]
        segments_intact = split_text_for_streaming(" ".join(sentences), max_chars=60)
        reconstructed = [
            sentence
            for sentence in sentences
            if any(sentence in segment for segment in segments_intact)
        ]
        assert sorted(reconstructed) == sorted(sentences)

        newlines_text = "Đoạn một có nội dung.\nĐoạn hai theo sau.\n\nĐoạn ba kết thúc."
        joined = " ".join(split_text_for_streaming(newlines_text, max_chars=200))
        assert "\n" not in joined
        for fragment in ("Đoạn một có nội dung.", "Đoạn hai theo sau.", "Đoạn ba kết thúc."):
            assert fragment in joined

    def test_segmentation_limits(self) -> None:
        run = "z" * 1200
        segments = split_text_for_streaming(run, max_chars=500)
        assert all(len(s) <= 500 for s in segments)
        assert "".join(segments) == run

        unit = "x" * 300 + " " + "y" * 300
        assert split_text_for_streaming(unit, max_chars=500) == ["x" * 300, "y" * 300]

        s1 = _sentence("Open", 40)
        giant = "w" * 700
        s2 = _sentence("Close", 40)
        mixed = split_text_for_streaming(f"{s1} {giant} {s2}", max_chars=200)
        assert all(len(s) <= 200 for s in mixed)
        assert any(giant.startswith(s.rstrip()) and s for s in mixed[:2])
        assert mixed[-1].endswith(s2)

        text = (
            "Tiếng Việt là ngôn ngữ quốc gia của Việt Nam. "
            "Chữ Quốc ngữ dùng nhiều dấu thanh khác nhau!"
        )
        segments = split_text_for_streaming(text, max_chars=40)
        joined = "".join(segments)
        assert len(joined) == len(text) - 3
        for char in "ếệữốềủấ":
            assert char in joined
        assert "?" not in joined


class StreamingFake(FakeVieneu):
    """FakeVieneu whose infer_stream yields TAGGED chunks and records calls.

    Each call emits full(1536, 1.0) then full(2304, 2.0) so tests can verify
    chunk ordering across segment joins.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.stream_texts: list[str] = []
        self.stream_kwargs: list[dict[str, Any]] = []

    def infer_stream(self, text, voice=None, **kw) -> Iterator[np.ndarray]:
        self.calls.append(("infer_stream", {"text": text, "voice": voice, "extra": dict(kw)}))
        self.stream_texts.append(text)
        self.stream_kwargs.append({"voice": voice, **kw})
        yield np.full(1536, 1.0, dtype=np.float32)
        yield np.full(2304, 2.0, dtype=np.float32)


class TestInferStreamChunked:
    """TTSEngine.infer_stream_chunked: chained per-segment SDK streams."""

    def test_chunked_order_and_kwargs(self) -> None:
        engine = make_engine(factory=lambda **kw: StreamingFake(**kw))
        text = " ".join(_sentence(f"Câu thứ {i}", 120) for i in range(8))
        expected_segments = split_text_for_streaming(text, max_chars=250)
        assert len(expected_segments) >= 2

        chunks = list(engine.infer_stream_chunked(text, max_chars=250))

        fake = FakeVieneu.instances[0]
        assert isinstance(fake, StreamingFake)
        assert fake.stream_texts == expected_segments
        # Two tagged chunks per segment: values cycle 1.0, 2.0 per segment.
        values = [float(np.unique(np.asarray(c))[0]) for c in chunks]
        n = len(expected_segments)
        assert len(chunks) == 2 * n
        assert values == ([1.0, 2.0] * n)
        assert chunks[0].shape == (1536,) and chunks[1].shape == (2304,)
        assert chunks[2].shape == (1536,)

        FakeVieneu.instances.clear()

        engine = make_engine(factory=lambda **kw: StreamingFake(**kw))
        text = " ".join(_sentence(f"Mẫu {i}", 90) for i in range(8))
        list(engine.infer_stream_chunked(text, voice="Minh", temperature=0.35))
        fake = FakeVieneu.instances[0]
        assert fake.stream_kwargs[0]["voice"] == "Minh"
        assert fake.stream_kwargs[0]["temperature"] == 0.35

        engine = make_engine(factory=lambda **kw: StreamingFake(**kw))
        list(engine.infer_stream_chunked("Ngắn gọn vậy thôi."))
        fake = FakeVieneu.instances[-1]
        assert fake.stream_kwargs[0]["temperature"] is None

    def test_chunked_errors_and_empty(self) -> None:
        class StreamBoom(FakeVieneu):
            def infer_stream(self, text, voice=None, **kw):
                yield silent(100)
                raise ValueError("codec exploded")

        engine = TTSEngine(factory=lambda **kw: StreamBoom(**kw))
        stream = engine.infer_stream_chunked("text ok")
        first = next(stream)
        assert first.shape == (100,)
        with pytest.raises(TTSEngineError, match="infer_stream failed") as excinfo:
            next(stream)
        assert isinstance(excinfo.value.__cause__, ValueError)

        FakeVieneu.instances.clear()

        def factory(**kw: Any):
            raise FileNotFoundError("No such file or directory: 'hf-cache/snapshots/x.onnx'")

        engine = TTSEngine(factory=factory)
        with pytest.raises(ModelsMissingError):
            next(engine.infer_stream_chunked("hi"))

        FakeVieneu.instances.clear()

        engine = make_engine()
        assert list(engine.infer_stream_chunked("   \n ")) == []
        assert engine.is_initialized  # lazy init ran (same seam as infer_stream)
        fake = FakeVieneu.instances[0]
        assert not any(op == "infer_stream" for op, _ in fake.calls)

    def test_max_chars_override_respected(self) -> None:
        engine = make_engine(factory=lambda **kw: StreamingFake(**kw))
        text = " ".join(_sentence(f"Trích đoạn số {i}", 80) for i in range(12))
        list(engine.infer_stream_chunked(text, max_chars=150))
        fake = FakeVieneu.instances[0]
        expected = split_text_for_streaming(text, max_chars=150)
        assert fake.stream_texts == expected
        assert all(len(seg) <= 150 for seg in fake.stream_texts)

    def test_lazy_factory_not_called_until_iteration(self) -> None:
        engine = make_engine()
        stream = engine.infer_stream_chunked("đợi đi")
        assert engine.is_initialized is False
        next(stream)
        assert engine.is_initialized is True


class TestManagedInstall:
    """Phase 1 Task 3: verified local installs configure only local SDK paths."""

    def _location(self, tmp_path: Path):
        from vienetts_app.core.model_manager import ManagedModelLocation

        return ManagedModelLocation(
            root=tmp_path,
            backbone_dir=tmp_path / "backbone",
            onnx_dir=tmp_path / "backbone" / "onnx_int8",
            codec_dir=tmp_path / "codec",
            format_version="official-v1",
            revision="2da0efab622a1722125991736524f080b751ef5b",
        )

    def test_auto_with_official_ready_resolves_onnx_and_managed(self, tmp_path: Path) -> None:
        from vienetts_app.core.engine import resolve_model_source
        from vienetts_app.core.models import Settings

        settings = Settings(backend="auto", model_repo="")
        backend, managed = resolve_model_source(settings, self._location(tmp_path))

        assert backend == "onnx"
        assert managed is not None

    @pytest.mark.parametrize(
        ("settings_kwargs", "expected_backend"),
        [
            pytest.param(
                {"backend": "torch", "model_repo": ""},
                "torch",
                id="explicit-torch",
            ),
            pytest.param(
                {"backend": "auto", "model_repo": "someone/custom"},
                None,
                id="custom-repo",
            ),
            pytest.param(
                {"backend": "auto", "model_repo": "", "model_cache_enabled": False},
                None,
                id="cache-disabled",
            ),
        ],
    )
    def test_never_uses_managed(
        self, tmp_path: Path, settings_kwargs: dict, expected_backend: str | None
    ) -> None:
        from vienetts_app.core.engine import resolve_model_source
        from vienetts_app.core.models import Settings

        settings = Settings(**settings_kwargs)
        backend, managed = resolve_model_source(settings, self._location(tmp_path))

        assert managed is None
        if expected_backend is not None:
            assert backend == expected_backend


def test_ready_managed_install_initializes_without_hub_access(tmp_path, monkeypatch) -> None:
    """Phase 1 Task 6: verified install uses only local paths, no Hub access."""
    import sys
    from pathlib import Path as _Path

    from vienetts_app.core import engine as _engine_module
    from vienetts_app.core.engine import TTSEngine
    from vienetts_app.core.model_manager import ManagedModelLocation

    hub_modules_before = {name for name in sys.modules if name.startswith("huggingface_hub")}
    location = ManagedModelLocation(
        root=tmp_path / "official-v1",
        backbone_dir=tmp_path / "official-v1" / "backbone",
        onnx_dir=tmp_path / "official-v1" / "backbone" / "onnx_int8",
        codec_dir=tmp_path / "official-v1" / "codec",
        format_version="official-v1",
        revision="2da0efab622a1722125991736524f080b751ef5b",
    )
    for directory in (location.backbone_dir, location.onnx_dir, location.codec_dir):
        directory.mkdir(parents=True, exist_ok=True)
    received: dict = {}

    class _LocalOnlyTTS:
        pass

    def fake_local_only_factory(**kwargs):
        received.update(kwargs)
        assert _Path(str(kwargs["backbone_repo"])).is_absolute()
        assert str(kwargs["backbone_repo"]).startswith(str(tmp_path))
        assert str(kwargs["onnx_dir"]).startswith(str(tmp_path))
        assert str(kwargs["codec_dir"]).startswith(str(tmp_path))
        fake_local_only_factory.received_local_paths = True
        return _LocalOnlyTTS()

    fake_local_only_factory.received_local_paths = False
    monkeypatch.setattr(_engine_module, "_default_factory", fake_local_only_factory)

    engine = TTSEngine(backend="onnx", managed_model=location)
    engine.initialize()
    assert fake_local_only_factory.received_local_paths is True
    assert received["backbone_repo"] == str(location.backbone_dir)
    assert received["onnx_dir"] == str(location.onnx_dir)
    assert received["codec_dir"] == str(location.codec_dir)
    new_hub_modules = {
        name for name in sys.modules if name.startswith("huggingface_hub")
    } - hub_modules_before
    assert not new_hub_modules


class TestDeferredAutoResolution:
    """Startup race fix: ``auto`` resolves at first init, once the driver probe
    has landed — a slow nvidia-smi must not pin the session to ONNX."""

    @staticmethod
    def _runtime(tmp_path: Path):
        from vienetts_app.core.cuda_runtime import CudaRuntimeLocation

        root = tmp_path / "runtime" / "cuda" / "cuda-cu128-v1"
        return CudaRuntimeLocation(
            root=root,
            site_packages=root / "site-packages",
            format_version="cuda-cu128-v1",
            platform_key="linux-x64",
            python_tag="cp313",
        )

    def test_the_deferred_gate_resolves_torch_or_onnx_per_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vienetts_app.core import engine as engine_module

        # A gate still probing waits, then resolves torch when it lands True.
        monkeypatch.setattr(engine_module, "activate_cuda_runtime", lambda _location: object())
        states: list[bool | None] = [None, None, True]

        engine = TTSEngine(
            backend="auto",
            cuda_runtime=self._runtime(tmp_path),
            cuda_driver_state=lambda: states.pop(0) if states else True,
            cuda_gate_timeout=2.0,
            factory=lambda **kw: FakeVieneu(**kw),
        )

        engine.initialize()

        assert FakeVieneu.instances[-1].init_kwargs["backend"] == "torch"

        activated: list[object] = []
        monkeypatch.setattr(engine_module, "activate_cuda_runtime", activated.append)

        # Gate answered False: resolve ONNX without activating the runtime.
        engine = TTSEngine(
            backend="auto",
            cuda_runtime=self._runtime(tmp_path),
            cuda_driver_state=lambda: False,
            factory=lambda **kw: FakeVieneu(**kw),
        )
        engine.initialize()
        assert FakeVieneu.instances[-1].init_kwargs["backend"] == "onnx"
        assert activated == []

        # A gate that never resolves times out to ONNX.
        engine = TTSEngine(
            backend="auto",
            cuda_runtime=self._runtime(tmp_path),
            cuda_driver_state=lambda: None,
            cuda_gate_timeout=0.1,
            factory=lambda **kw: FakeVieneu(**kw),
        )
        engine.initialize()
        assert FakeVieneu.instances[-1].init_kwargs["backend"] == "onnx"

        # Without a managed runtime the gate is never consulted.
        gate_calls: list[bool] = []

        def gate() -> bool | None:
            gate_calls.append(True)
            return True

        engine = TTSEngine(
            backend="auto",
            cuda_driver_state=gate,
            factory=lambda **kw: FakeVieneu(**kw),
        )
        engine.initialize()
        assert FakeVieneu.instances[-1].init_kwargs["backend"] == "onnx"
        assert gate_calls == []

    def test_torch_upgrade_drops_the_managed_cpu_baseline_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vienetts_app.core import engine as engine_module
        from vienetts_app.core.model_manager import ManagedModelLocation

        monkeypatch.setattr(engine_module, "activate_cuda_runtime", lambda _location: object())
        baseline = ManagedModelLocation(
            root=tmp_path,
            backbone_dir=tmp_path / "backbone",
            onnx_dir=tmp_path / "backbone" / "onnx_int8",
            codec_dir=tmp_path / "codec",
            format_version="official-v1",
            revision="2da0efab622a1722125991736524f080b751ef5b",
        )
        observed: dict[str, Any] = {}

        def factory(**kwargs: Any) -> Any:
            observed.update(kwargs)
            return FakeVieneu(**kwargs)

        engine = TTSEngine(
            backend="auto",
            managed_model=baseline,
            cuda_runtime=self._runtime(tmp_path),
            cuda_driver_state=lambda: True,
            factory=factory,
        )

        engine.initialize()

        assert observed["backend"] == "torch"
        assert "backbone_repo" not in observed
        assert "onnx_dir" not in observed
        assert "codec_dir" not in observed


class TestInferBatchChunked:
    def test_batch_streams_per_segment_and_wraps_failures(self) -> None:
        engine = make_engine()
        wavs = engine.infer_batch(["hello world", "second text"], voice="Adam")
        assert len(wavs) == 2
        fake = FakeVieneu.instances[0]
        kinds = [kind for kind, _ in fake.calls]
        assert "infer_batch" not in kinds
        assert kinds.count("infer_stream") == 2
        for wav in wavs:
            assert len(wav) == 15_360 + 23_040

        # An empty text still dispatches once, like the worker path.
        engine = make_engine()
        (wav,) = engine.infer_batch(["   "])
        fake = FakeVieneu.instances[-1]
        assert [kind for kind, _ in fake.calls] == ["infer_stream"]
        assert len(wav) == 15_360 + 23_040

        # An SDK failure wraps as an engine error.
        class ExplodingStream(FakeVieneu):
            def infer_stream(self, text, voice=None, **kw):
                raise RuntimeError("ort gone")

        engine = TTSEngine(factory=lambda **kw: ExplodingStream(**kw))
        with pytest.raises(TTSEngineError, match="infer_batch failed"):
            engine.infer_batch(["hi"])


class TestEnsureThreadSafety:
    def test_concurrent_first_use_initializes_once(self) -> None:
        import threading
        import time

        calls = 0
        lock = threading.Lock()

        def factory(**kwargs):
            nonlocal calls
            with lock:
                calls += 1
            time.sleep(0.01)
            return FakeVieneu(**kwargs)

        engine = TTSEngine(factory=factory)
        barrier = threading.Barrier(8)
        errors: list[BaseException] = []

        def use() -> None:
            try:
                barrier.wait(timeout=10)
                engine.initialize()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=use) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert errors == []
        assert calls == 1


# --------------------------------------------------------------------------- #
# engine-provider seam
# --------------------------------------------------------------------------- #


class ProviderEngine:
    """Duck-typed engine double: records what the provider passes through."""

    def __init__(self, *, initialized: bool = False) -> None:
        self.is_initialized = initialized
        self.initialized_calls = 0
        self.closed = 0
        self.calls: list[tuple[str, Any, Any]] = []
        self.voice_calls: list[tuple[Any, ...]] = []
        self.persisted = 0

    def initialize(self) -> None:
        self.initialized_calls += 1
        self.is_initialized = True

    def warm_text_pipeline(self) -> None:
        self.warmed = getattr(self, "warmed", 0) + 1

    def infer_stream(self, text, voice=None, temperature=None):
        self.calls.append((text, voice, temperature))
        yield np.zeros(4, dtype=np.float32)

    def add_voice(self, name, ref_clip, *, denoise=True, save=False) -> str:
        self.voice_calls.append(("add", name, str(ref_clip), denoise, save))
        return name

    def remove_voice(self, name, *, save=False) -> None:
        self.voice_calls.append(("remove", name, save))

    def denoise(self, clip_path, out_path=None, max_seconds=None):
        self.voice_calls.append(("denoise", str(clip_path)))
        return np.full(100, 0.3, dtype=np.float32), 44_100

    def persist_voices(self) -> None:
        self.persisted += 1

    def close(self) -> None:
        self.closed += 1


class QwenProviderDouble:
    """A provider whose profile is a Qwen host (the real one lives in core.qwen_engine)."""

    profile = QWEN_CUSTOM

    def __init__(self) -> None:
        self.cancels: list[str] = []
        self.voice_ops: list[Any] = []

    @property
    def is_initialized(self) -> bool:
        return False

    def initialize(self) -> None:
        return None

    def infer_stream(self, text, **kwargs):
        yield np.zeros(3, dtype=np.float32)

    def cancel(self, job_id: str) -> bool:
        self.cancels.append(job_id)
        return True

    def voice_op(self, op: Any) -> dict[str, Any]:
        self.voice_ops.append(op)
        return {"op": op.op, "name": op.name}

    def close(self) -> None:
        return None


class BareEngine:
    """No ``initialize``/``close``/``is_initialized`` at all (legacy double)."""

    def infer_stream(self, text, voice=None, temperature=None):
        yield np.zeros(2, dtype=np.float32)


class TestVieNeuProvider:
    def test_delegates_synthesis_with_the_request_settings(self) -> None:
        engine = ProviderEngine()
        provider = VieNeuProvider(engine)
        chunks = list(provider.infer_stream("hello", voice="Ryan", temperature=0.4, job_id="job-1"))
        assert len(chunks) == 1
        assert engine.calls == [("hello", "Ryan", 0.4)]
        assert provider.profile == VIENEU
        # VieNeu streams SDK chunks and cannot be interrupted mid-call; the
        # worker's own per-job cancel event is the seam.
        assert provider.cancel("job-1") is False

        # Lifecycle and capability calls delegate; a bare engine answers
        # False and skips optional seams safely.
        engine = ProviderEngine()
        provider = VieNeuProvider(engine)
        assert provider.is_initialized is False
        provider.initialize()
        assert provider.is_initialized is True
        assert engine.initialized_calls == 1
        provider.close()
        assert engine.closed == 1
        provider.warm_text_pipeline()
        assert engine.warmed == 1
        bare = VieNeuProvider(BareEngine())
        assert bare.is_initialized is False
        bare.warm_text_pipeline()  # must not raise

    def test_voice_ops_delegate_and_persist_the_sdk_registry(self) -> None:
        engine = ProviderEngine()
        provider = VieNeuProvider(engine)

        value = provider.voice_op(
            VoiceOp(op="add", name="MyVoice", clip_path="/tmp/ref.wav", denoise=False)
        )
        assert value == {"op": "add", "name": "MyVoice"}
        assert engine.voice_calls == [("add", "MyVoice", "/tmp/ref.wav", False, False)]
        assert engine.persisted == 1

        value = provider.voice_op(VoiceOp(op="remove", name="Doomed"))
        assert value == {"op": "remove", "name": "Doomed"}
        assert engine.voice_calls[-1] == ("remove", "Doomed", False)
        assert engine.persisted == 2

        value = provider.voice_op(VoiceOp(op="denoise", clip_path="/tmp/ref.wav"))
        assert value["op"] == "denoise"
        assert value["sample_rate"] == 44_100
        assert value["audio"].shape == (100,)
        assert engine.voice_calls[-1] == ("denoise", "/tmp/ref.wav")
        assert engine.persisted == 2  # denoise does not persist

        # A voice op with no engine is actionable, not a crash; an engine
        # without a persistence seam skips it quietly.
        with pytest.raises(TTSEngineError, match="no VieNeu-TTS engine"):
            VieNeuProvider(None).voice_op(VoiceOp(op="remove", name="Doomed"))

        class BareVoiceEngine:
            def add_voice(self, name, ref_clip, *, denoise=True, save=False) -> str:
                return name

        assert VieNeuProvider(BareVoiceEngine()).voice_op(
            VoiceOp(op="add", name="V", clip_path="/r.wav")
        ) == {"op": "add", "name": "V"}


class TestEngineProviders:
    def test_for_engine_serves_context_less_jobs_with_the_same_provider(self) -> None:
        providers = EngineProviders.for_engine(ProviderEngine())
        assert providers.default is providers.by_profile[VIENEU]
        assert providers.provider_for(None) is providers.default
        assert providers.provider_for(context_for(VIENEU)) is providers.default

    def test_a_context_or_profile_selects_its_own_provider(self) -> None:
        vieNeu = VieNeuProvider(ProviderEngine())
        qwen = QwenProviderDouble()
        providers = EngineProviders(by_profile={VIENEU: vieNeu, QWEN_CUSTOM: qwen}, default=vieNeu)
        assert providers.provider_for(context_for(VIENEU)) is vieNeu
        assert (
            providers.provider_for(context_for(QWEN_CUSTOM, language="en", voice_id="Vivian"))
            is qwen
        )
        assert providers.provider_for(None) is vieNeu
        # Voice ops select by profile too.
        assert providers.provider_for_profile(QWEN_CUSTOM) is qwen
        assert providers.provider_for_profile(None) is vieNeu
        with pytest.raises(EngineProviderError, match="not available in this worker"):
            providers.provider_for_profile(QWEN_BASE)

        # A GGUF-stamped context cannot resolve to the PyTorch provider: the
        # only Qwen provider today serves official weights, so a context that
        # names the native engine fails loudly instead of substituting.
        from vienetts_app.core import qwen_variants as qv

        providers = EngineProviders(by_profile={QWEN_CUSTOM: qwen})
        gguf = context_for(
            QWEN_CUSTOM,
            language="en",
            voice_id="Vivian",
            variant=qv.variant_for(QWEN_CUSTOM, model_format="gguf"),
        )
        with pytest.raises(EngineProviderError, match="qwentts_cpp"):
            providers.provider_for(gguf)
        official = context_for(QWEN_CUSTOM, language="en", voice_id="Vivian")
        assert providers.provider_for(official) is qwen

    def test_a_missing_or_defaultless_provider_is_actionable(self) -> None:
        providers = EngineProviders.for_engine(ProviderEngine())
        context = context_for(QWEN_CUSTOM, language="en", voice_id="Vivian")
        with pytest.raises(EngineProviderError, match="not available in this worker"):
            providers.provider_for(context)
        # A worker with no default engine explains itself for either seam.
        providers = EngineProviders(by_profile={VIENEU: VieNeuProvider(ProviderEngine())})
        with pytest.raises(EngineProviderError, match="no default engine"):
            providers.provider_for_profile(None)
        with pytest.raises(EngineProviderError, match="no default engine"):
            providers.provider_for(None)

    def test_invalid_provider_maps_are_rejected_with_reasons(self) -> None:
        with pytest.raises(EngineProviderError, match="unknown engine profile"):
            EngineProviders(by_profile={"qwen_9b": VieNeuProvider(ProviderEngine())})
        with pytest.raises(EngineProviderError, match="serves 'vieneu', not 'qwen_custom_0_6b'"):
            EngineProviders(by_profile={QWEN_CUSTOM: VieNeuProvider(ProviderEngine())})

        class NotAProvider:
            profile = VIENEU

        with pytest.raises(EngineProviderError, match="must implement infer_stream"):
            EngineProviders(by_profile={VIENEU: NotAProvider()})

        class NoVoiceOp:
            profile = VIENEU

            def infer_stream(self, text, **kwargs):
                yield np.zeros(1, dtype=np.float32)

            def initialize(self) -> None: ...

            def cancel(self, job_id: str) -> bool:
                return False

            def close(self) -> None: ...

        with pytest.raises(EngineProviderError, match="must implement voice_op"):
            EngineProviders(by_profile={VIENEU: NoVoiceOp()})

        class NoProfile:
            def infer_stream(self, text, **kwargs):
                yield np.zeros(1, dtype=np.float32)

            def initialize(self) -> None: ...

            def cancel(self, job_id: str) -> bool:
                return False

            def voice_op(self, op: Any) -> dict[str, Any]:
                return {}

            def close(self) -> None: ...

        with pytest.raises(EngineProviderError, match="must declare its engine profile"):
            EngineProviders(by_profile={VIENEU: NoProfile()})

    def test_the_mapping_is_frozen_and_copied_from_the_callers(self) -> None:
        providers = EngineProviders.for_engine(ProviderEngine())
        with pytest.raises(TypeError):
            providers.by_profile[QWEN_CUSTOM] = VieNeuProvider(ProviderEngine())  # type: ignore[index]
        source: dict[Any, Any] = {VIENEU: VieNeuProvider(ProviderEngine())}
        providers = EngineProviders(by_profile=source)
        source.clear()
        assert VIENEU in providers.by_profile


class TestOrtTuning:
    """ORT session knobs (perf track 7.1). Defaults reproduce the SDK's own
    session options; set knobs reach every session the SDK builds through a
    temporary ``onnxruntime.InferenceSession`` seam around construction."""

    @staticmethod
    def sdk_like_factory(ort: Any, built: list[tuple[str, int, str]]) -> Any:
        # Mirrors OnnxV3LiteEngine: ONE shared SessionOptions for every
        # session, spinning off, intra threads fixed before the first session.
        def factory(**_kw: Any) -> FakeVieneu:
            so = ort.SessionOptions()
            so.inter_op_num_threads = 1
            so.add_session_config_entry("session.intra_op.allow_spinning", "0")
            so.intra_op_num_threads = 5
            for name in ("vieneu_prefill.onnx", "vieneu_acoustic_cached.onnx", "codec.onnx"):
                ort.InferenceSession(f"/models/{name}", so, providers=["CPUExecutionProvider"])
            assert so.intra_op_num_threads == 5  # the shared options are restored
            return FakeVieneu()

        return factory

    @pytest.fixture
    def ort(self, monkeypatch):
        ort = pytest.importorskip("onnxruntime")
        built: list[tuple[str, int, str]] = []

        def recording_session(path, sess_options=None, *_a, **_kw):
            try:
                spin = sess_options.get_session_config_entry("session.intra_op.allow_spinning")
            except RuntimeError:
                spin = None  # unset → ORT's default
            built.append((Path(path).name, sess_options.intra_op_num_threads, spin))
            return object()

        monkeypatch.setattr(ort, "InferenceSession", recording_session)
        return ort, built, recording_session

    def test_defaults_leave_the_sdk_session_options_untouched(self, ort) -> None:
        module, built, recording = ort
        tuning = engine_module.OrtTuning()
        assert tuning.is_default
        engine = TTSEngine(factory=self.sdk_like_factory(module, built), ort_tuning=tuning)
        engine.initialize()
        assert built == [
            ("vieneu_prefill.onnx", 5, "0"),
            ("vieneu_acoustic_cached.onnx", 5, "0"),
            ("codec.onnx", 5, "0"),
        ]
        assert module.InferenceSession is recording

    def test_set_knobs_reach_every_sdk_session(self, ort) -> None:
        module, built, recording = ort
        tuning = engine_module.OrtTuning(step_session_single_thread=True, spin_during_job=True)
        assert not tuning.is_default
        engine = TTSEngine(factory=self.sdk_like_factory(module, built), ort_tuning=tuning)
        engine.initialize()
        assert built == [
            ("vieneu_prefill.onnx", 5, "1"),
            ("vieneu_acoustic_cached.onnx", 1, "1"),  # the tiny per-step session
            ("codec.onnx", 5, "1"),
        ]
        # The seam is temporary: later sessions (lazy cloning encoders, other
        # engines) see the real class again.
        assert module.InferenceSession is recording

        # The seam is also removed when construction fails partway.
        def failing(**_kw: Any) -> Any:
            raise RuntimeError("boom")

        engine = TTSEngine(
            factory=failing, ort_tuning=engine_module.OrtTuning(spin_during_job=True)
        )
        with pytest.raises(Exception, match="boom"):
            engine.initialize()
        assert module.InferenceSession is recording

        # The knobs validate at construction.
        with pytest.raises(ValueError):
            engine_module.OrtTuning(blas_threads=0)
        with pytest.raises(ValueError):
            engine_module.OrtTuning(blas_threads=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            engine_module.OrtTuning(spin_during_job="yes")  # type: ignore[arg-type]

    def test_the_blas_cap_sets_unset_thread_variables_only(self) -> None:
        from vienetts_app.core.performance import (
            BLAS_CAP_MARKER,
            apply_blas_thread_cap,
            strip_applied_blas_cap,
        )

        env = {"MKL_NUM_THREADS": "3"}
        apply_blas_thread_cap(None, env)
        assert env == {"MKL_NUM_THREADS": "3"}
        apply_blas_thread_cap(2, env)
        assert env == {
            "MKL_NUM_THREADS": "3",  # an explicit environment wins
            "OPENBLAS_NUM_THREADS": "2",
            BLAS_CAP_MARKER: "OPENBLAS_NUM_THREADS",  # only what the app set
        }
        # Child processes (Qwen hosts) get the user's variables, not the app's cap.
        strip_applied_blas_cap(env)
        assert env == {"MKL_NUM_THREADS": "3"}

    def test_options_without_the_spin_key_keep_ort_default(self, ort) -> None:
        module, built, _recording = ort

        def bare_factory(**_kw: Any) -> FakeVieneu:
            so = module.SessionOptions()  # the SDK never set the spin key
            so.intra_op_num_threads = 3
            module.InferenceSession("/m/vieneu_acoustic_cached.onnx", so)
            return FakeVieneu()

        tuning = engine_module.OrtTuning(step_session_single_thread=True)
        TTSEngine(factory=bare_factory, ort_tuning=tuning).initialize()
        assert built == [("vieneu_acoustic_cached.onnx", 1, None)]


class TestExportChunkFrames:
    """perf track 7.2: export (non-live) streams may ask the SDK's frame-level
    stream for a larger codec chunk cap; live streams never do, and the knob
    is off by default. The pinned SDK's top-level ``infer_stream`` drops
    unknown kwargs, so the request goes through its inner engine."""

    class InnerEngine:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def infer_stream(self, phonemes=None, chunk_frames: int = 25, **kw: Any):
            self.calls.append({"chunk_frames": chunk_frames, **kw})
            yield np.zeros(480, dtype=np.float32)

    class SdkLike(FakeVieneu):
        # Mirrors vieneu.v3turbo.Vieneu.infer_stream: fetches the inner
        # engine's infer_stream once, then never forwards chunk_frames.
        def __init__(self, **kw: Any) -> None:
            super().__init__(**kw)
            self.engine = TestExportChunkFrames.InnerEngine()

        def infer_stream(self, text, voice=None, temperature=None, **_kw):
            stream_fn = getattr(self.engine, "infer_stream", None)
            yield from stream_fn(phonemes=text, max_new_frames=300)

    def chunk_requests(self, **engine_kw: Any) -> tuple[TTSEngine, Any]:
        engine = TTSEngine(factory=lambda **kw: self.SdkLike(**kw), **engine_kw)
        return engine, engine._ensure().engine

    def test_export_streams_request_the_configured_chunk_cap(self) -> None:
        engine, inner = self.chunk_requests(export_chunk_frames=25)
        list(engine.infer_stream("xin chào", export=True))
        assert [c["chunk_frames"] for c in inner.calls] == [25]
        # The seam is removed after the stream: the next call is untouched.
        assert "infer_stream" not in vars(inner)

        # Live streams never request it, and the knob is off by default.
        engine, inner = self.chunk_requests(export_chunk_frames=50)
        list(engine.infer_stream("xin chào"))
        list(engine.infer_stream("xin chào", export=False))
        assert inner.calls == [{"chunk_frames": 25, "max_new_frames": 300}] * 2

        engine, inner = self.chunk_requests()
        list(engine.infer_stream("xin chào", export=True))
        assert inner.calls == [{"chunk_frames": 25, "max_new_frames": 300}]

        # An SDK without an inner stream seam is left alone, and the knob
        # validates at construction.
        engine = TTSEngine(factory=lambda **kw: FakeVieneu(**kw), export_chunk_frames=25)
        assert list(engine.infer_stream("a", export=True))
        with pytest.raises(ValueError):
            TTSEngine(factory=FakeVieneu, export_chunk_frames=0)

        # An instance-level inner stream is restored after the call.
        engine, inner = self.chunk_requests(export_chunk_frames=40)
        own = inner.infer_stream  # bound method, now pinned on the instance
        inner.infer_stream = own
        list(engine.infer_stream("a", export=True))
        assert vars(inner)["infer_stream"] is own
        assert inner.calls[-1]["chunk_frames"] == 40

    def test_the_provider_marks_export_calls(self) -> None:
        calls: list[dict[str, Any]] = []

        class Recording:
            def infer_stream(self, text, voice=None, temperature=None, **kw):
                calls.append(kw)
                yield np.zeros(1, dtype=np.float32)

        provider = VieNeuProvider(Recording())
        list(provider.infer_stream("a"))
        list(provider.infer_stream_export("a"))
        assert calls == [{}, {"export": True}]


class TestBatchedExport:
    """perf track 7.3: on the PyTorch backend an export job's segments may go
    through the SDK's batch-native ``infer_batch`` in bounded groups. ONNX
    never batches (the SDK runs a batch sequentially on CPU anyway), and the
    flag is off by default."""

    class BatchSdk(FakeVieneu):
        def __init__(self, sdk_backend: str, **kw: Any) -> None:
            super().__init__(**kw)
            self.backend = sdk_backend
            self.batches: list[tuple[list[str], dict[str, Any]]] = []

        def infer_batch(self, texts, voice=None, **kw) -> list[np.ndarray]:
            self.batches.append((list(texts), {"voice": voice, **kw}))
            return [np.full(10, float(t[1:]), dtype=np.float32) for t in texts]

    TEXTS = [f"s{i}" for i in range(7)]

    def engine(self, backend: str = "pytorch", **engine_kw: Any) -> tuple[TTSEngine, Any]:
        engine = TTSEngine(factory=lambda **kw: self.BatchSdk(backend, **kw), **engine_kw)
        return engine, engine._ensure()

    def test_pytorch_groups_are_bounded_and_yield_in_order(self) -> None:
        engine, sdk = self.engine(export_batch_size=3)
        out = list(engine.infer_export_segments(self.TEXTS, voice="Adam", temperature=0.5))
        assert [texts for texts, _kw in sdk.batches] == [self.TEXTS[0:3], self.TEXTS[3:6], ["s6"]]
        assert all(kw["voice"] == "Adam" and kw["temperature"] == 0.5 for _t, kw in sdk.batches)
        assert [index for index, _wav in out] == list(range(7))
        assert [float(wav[0]) for _index, wav in out] == [float(i) for i in range(7)]
        assert all(wav.dtype == np.float32 for _index, wav in out)

    def test_onnx_never_batches(self) -> None:
        engine, sdk = self.engine("onnx", export_batch_size=3)
        out = list(engine.infer_export_segments(self.TEXTS[:2]))
        assert sdk.batches == []
        assert [index for index, _wav in out] == [0, 0, 1, 1]  # SDK stream chunks
        assert [c for c, _kw in sdk.calls] == ["infer_stream", "infer_stream"]

        # And the flag is off by default on either backend.
        engine, sdk = self.engine()
        list(engine.infer_export_segments(self.TEXTS[:2]))
        assert sdk.batches == []

    def test_export_batch_config_and_failure(self) -> None:
        # An unset temperature keeps the SDK default.
        engine, sdk = self.engine(export_batch_size=4)
        list(engine.infer_export_segments(self.TEXTS[:2]))
        assert "temperature" not in sdk.batches[0][1]

        # The flag validates.
        for bad in (0, -1, True, 2.0):
            with pytest.raises(ValueError):
                TTSEngine(factory=FakeVieneu, export_batch_size=bad)

        # An SDK batch failure is an engine error.
        engine, sdk = self.engine(export_batch_size=2)

        def boom(*_a: Any, **_kw: Any) -> list[np.ndarray]:
            raise RuntimeError("cuda oom")

        sdk.infer_batch = boom
        with pytest.raises(TTSEngineError, match="cuda oom"):
            list(engine.infer_export_segments(self.TEXTS[:3]))

    def test_the_provider_delegates_and_falls_back_for_plain_engines(self) -> None:
        engine, sdk = self.engine(export_batch_size=8)
        provider = VieNeuProvider(engine)
        out = list(provider.infer_stream_segments(self.TEXTS[:3], voice="Adam"))
        assert [index for index, _wav in out] == [0, 1, 2]
        assert [texts for texts, _kw in sdk.batches] == [self.TEXTS[:3]]

        calls: list[tuple[str, dict[str, Any]]] = []

        class Plain:  # a duck-typed engine without the batched seam
            def infer_stream(self, text, voice=None, temperature=None, **kw):
                calls.append((text, kw))
                yield np.zeros(1, dtype=np.float32)

        out = list(VieNeuProvider(Plain()).infer_stream_segments(["a", "b"]))
        assert [index for index, _wav in out] == [0, 1]
        assert calls == [("a", {"export": True}), ("b", {"export": True})]


class TestSdkPatchLockAndVoiceIsolation:
    """FR-1.5: serialize global SDK/ORT monkey-patches & isolate corrupt voices.json."""

    def test_sdk_patch_lock_serializes_concurrent_patches_and_nests_cleanly(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading
        import time

        import vieneu
        import vieneu._v3_turbo_engine.onnx_runtime_lite as onnx_lite

        ort = pytest.importorskip("onnxruntime")

        assert hasattr(engine_module, "_SDK_PATCH_LOCK")

        # 1. Concurrent _default_factory(codec_dir=...) calls must serialize
        #    and restore OnnxV3LiteEngine.__init__ without race corruption.
        active = 0
        max_active = 0
        state_lock = threading.Lock()
        seen_codecs: list[str] = []

        def orig_onnx_init(self: Any, *a: Any, **kw: Any) -> None:
            seen_codecs.append(str(kw.get("codec_dir")))

        monkeypatch.setattr(onnx_lite.OnnxV3LiteEngine, "__init__", orig_onnx_init)

        def slow_vieneu(**kw: Any) -> str:
            nonlocal active, max_active
            with state_lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.03)
                onnx_lite.OnnxV3LiteEngine(checkpoint_path="dummy")
            finally:
                with state_lock:
                    active -= 1
            return str(kw["codec_dir"])

        monkeypatch.setattr(vieneu, "Vieneu", slow_vieneu)
        barrier = threading.Barrier(3)
        errors: list[BaseException] = []

        def run_factory(idx: int) -> None:
            try:
                barrier.wait(timeout=5)
                engine_module._default_factory(backend="onnx", codec_dir=f"/codec/{idx}")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=run_factory, args=(i,)) for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert errors == []
        assert max_active == 1, "concurrent _default_factory patches overlapped"
        assert sorted(seen_codecs) == ["/codec/0", "/codec/1", "/codec/2"]
        assert onnx_lite.OnnxV3LiteEngine.__init__ is orig_onnx_init

        # 2. Concurrent _ort_session_tuning blocks must serialize and restore
        #    ort.InferenceSession cleanly.
        orig_session = ort.InferenceSession
        ort_active = 0
        ort_max_active = 0
        barrier2 = threading.Barrier(3)

        def run_ort_patch() -> None:
            nonlocal ort_active, ort_max_active
            try:
                barrier2.wait(timeout=5)
                with engine_module._ort_session_tuning(
                    engine_module.OrtTuning(spin_during_job=True)
                ):
                    with state_lock:
                        ort_active += 1
                        ort_max_active = max(ort_max_active, ort_active)
                    try:
                        time.sleep(0.03)
                    finally:
                        with state_lock:
                            ort_active -= 1
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads2 = [threading.Thread(target=run_ort_patch) for _ in range(3)]
        for t in threads2:
            t.start()
        for t in threads2:
            t.join(timeout=10)
        assert errors == []
        assert ort_max_active == 1, "concurrent _ort_session_tuning patches overlapped"
        assert ort.InferenceSession is orig_session

        # 3. Nesting _ort_session_tuning around _default_factory(codec_dir=...)
        #    on the SAME thread (managed ONNX model + ORT tuning) must not deadlock.
        nested_done = threading.Event()
        nested_errors: list[BaseException] = []

        def run_nested() -> None:
            try:
                with engine_module._ort_session_tuning(
                    engine_module.OrtTuning(step_session_single_thread=True)
                ):
                    engine_module._default_factory(backend="onnx", codec_dir="/codec/nested")
                nested_done.set()
            except BaseException as exc:  # noqa: BLE001
                nested_errors.append(exc)

        t_nested = threading.Thread(target=run_nested, daemon=True)
        t_nested.start()
        assert nested_done.wait(timeout=5.0), "nested ORT + codec_dir patch deadlocked"
        assert nested_errors == []
        assert ort.InferenceSession is orig_session
        assert onnx_lite.OnnxV3LiteEngine.__init__ is orig_onnx_init

    def test_corrupt_voices_json_entries_are_skipped_and_tts_published_after_merge(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        voices_dir = tmp_path / "voices"
        voices_dir.mkdir()
        write_asset(
            voices_dir / "voices.json",
            {
                "GoodBefore": {
                    "description": "ok1",
                    "speaker_emb": [0.25, -0.25],
                    "codes": [1, 2],
                },
                "BadEmb": {
                    "description": "corrupt emb",
                    "speaker_emb": ["not-a-float"],
                    "codes": [1],
                },
                "BadCodes": {
                    "description": "corrupt codes",
                    "speaker_emb": [0.1],
                    "codes": "not-a-list",
                },
                "BadJagged": {
                    "description": "jagged",
                    "speaker_emb": [[1.0, 2.0], [3.0]],
                    "codes": [3],
                },
                "GoodAfter": {
                    "description": "ok2",
                    "speaker_emb": [0.5, 0.5],
                    "codes": [4, 5],
                },
            },
        )
        observed_initialized_during_merge: list[bool] = []
        engine = make_engine(voices_dir=voices_dir)
        orig_merge = engine._merge_persisted_voices  # noqa: SLF001

        def spy_merge(tts: Any) -> None:
            observed_initialized_during_merge.append(engine.is_initialized)
            orig_merge(tts)

        monkeypatch.setattr(engine, "_merge_persisted_voices", spy_merge)
        with caplog.at_level("WARNING", logger=engine_module.__name__):
            engine.initialize()

        assert observed_initialized_during_merge == [False], (
            "self._tts was published before persisted voices finished merging"
        )
        assert engine.is_initialized is True
        tts = FakeVieneu.instances[-1]
        assert "GoodBefore" in tts._preset_voices
        assert "GoodAfter" in tts._preset_voices
        assert "BadEmb" not in tts._preset_voices
        assert "BadCodes" not in tts._preset_voices
        assert "BadJagged" not in tts._preset_voices
        assert any("BadEmb" in rec.message for rec in caplog.records)
        assert any("BadCodes" in rec.message for rec in caplog.records)
        assert any("BadJagged" in rec.message for rec in caplog.records)

        # If _merge_persisted_voices fails unexpectedly, self._tts must NOT be
        # left published in a half-initialized state, and the tts is closed.
        FakeVieneu.instances.clear()
        engine2 = make_engine(voices_dir=voices_dir)

        def boom_merge(_tts: Any) -> None:
            raise RuntimeError("merge exploded")

        monkeypatch.setattr(engine2, "_merge_persisted_voices", boom_merge)
        with pytest.raises(RuntimeError, match="merge exploded"):
            engine2.initialize()
        assert engine2.is_initialized is False
        assert FakeVieneu.instances[-1].closed is True


class TestVieneu386Adoption:
    """vieneu 3.8.6: 25/11 voices, featured/aliases, pad strip, CUDA seam, Nano, phonemes."""

    def test_real_386_voice_catalogs_featured_and_aliases(self, tmp_path: Path) -> None:
        from vienetts_app.core.engine import (
            featured_voice_ranks,
            resolve_voice_alias,
            saved_voice_names,
            voice_aliases,
        )

        turbo = preset_voices(mode="v3turbo")
        assert len(turbo) == 25
        ranks = featured_voice_ranks(mode="v3turbo")
        assert len(ranks) == 10
        # Featured editors' picks lead the catalog in ascending rank order.
        top_names = [entry["name"] for entry in turbo[:10]]
        assert top_names == [name for name, _ in sorted(ranks.items(), key=lambda kv: kv[1])]

        aliases = voice_aliases(mode="v3turbo")
        assert aliases["Minh Quân"] == "Hải Đăng"
        assert resolve_voice_alias("Minh Quân Pro") == "Hải Đăng"
        assert resolve_voice_alias("Anh Khôi") == "Thiện Minh"
        assert resolve_voice_alias("Mạnh Dũng") == "Quốc Tuấn"
        assert resolve_voice_alias("Adam") == "Adam"

        # Persisted file holding a renamed preset alias must NOT appear as a clone.
        voices_dir = tmp_path / "voices"
        voices_dir.mkdir()
        write_asset(
            voices_dir / "voices.json",
            {
                "Minh Quân": {"speaker_emb": [0.1]},
                "CustomClone": {"speaker_emb": [0.2]},
            },
        )
        assert saved_voice_names(voices_dir, mode="v3turbo") == ["CustomClone"]

        # Nano catalog has 11 presets and reads its own voices_nano.json file.
        nano = preset_voices(mode="v3nano")
        assert len(nano) == 11
        write_asset(
            voices_dir / "voices_nano.json",
            {"Minh Quân": {"speaker_emb": [0.1]}, "NanoClone": {"speaker_emb": [0.3]}},
        )
        assert saved_voice_names(voices_dir, mode="v3nano") == ["NanoClone"]

    def test_merge_strips_legacy_encoder_pad_frame_and_skips_aliases(self, tmp_path: Path) -> None:
        from vieneu_utils.core_utils import ENCODER_PAD_CODE

        voices_dir = tmp_path / "voices"
        voices_dir.mkdir()
        write_asset(
            voices_dir / "voices.json",
            {
                "OldClone": {
                    "speaker_emb": [0.1, 0.2],
                    "codes": [[10, 20], [30, 40], [ENCODER_PAD_CODE, 0]],
                },
                "Minh Quân": {"speaker_emb": [0.9], "codes": [[1, 2]]},
            },
        )

        class AliasedFake(FakeVieneu):
            def __init__(self, **kw: Any) -> None:
                super().__init__(**kw)
                self._preset_voices["Hải Đăng"] = {"description": "preset"}
                self._voice_aliases = {"Minh Quân": "Hải Đăng"}

        engine = TTSEngine(factory=AliasedFake, voices_dir=voices_dir)
        engine.initialize()
        tts = FakeVieneu.instances[-1]
        assert "Minh Quân" not in tts._preset_voices
        restored = tts._preset_voices["OldClone"]["codes"]
        assert restored.shape == (2, 2)
        assert restored.tolist() == [[10, 20], [30, 40]]

    def test_cuda_stream_chunk_frames_skips_fused_pytorch_scheduler(self) -> None:
        from vienetts_app.core.engine import _sdk_stream_chunk_frames

        seen_kwargs: list[dict[str, Any]] = []

        class Inner:
            def infer_stream(self, **kw: Any) -> None:
                seen_kwargs.append(kw)

        class FusedCudaTts:
            backend = "pytorch"
            engine = Inner()

            def _fused_available(self) -> bool:
                return True

        tts = FusedCudaTts()
        with _sdk_stream_chunk_frames(tts, 50):
            tts.engine.infer_stream(phonemes="x")
        assert seen_kwargs == [{"phonemes": "x"}]

        # Non-fused PyTorch / ONNX still receives the export chunk_frames cap.
        class UnfusedTts:
            backend = "onnx"
            engine = Inner()

        tts_onnx = UnfusedTts()
        with _sdk_stream_chunk_frames(tts_onnx, 50):
            tts_onnx.engine.infer_stream(phonemes="y")
        assert seen_kwargs[-1] == {"phonemes": "y", "chunk_frames": 50}

    def test_v3nano_mode_resamples_24k_to_48k_and_isolates_clones(self, tmp_path: Path) -> None:
        from vienetts_app.core.engine_profiles import VIENEU_NANO
        from vienetts_app.core.synthesis_context import GenerationSettings, context_for

        captured_init: list[dict[str, Any]] = []

        class FakeNanoTts:
            sample_rate = 24_000
            backend = "onnx"

            def __init__(self, **kw: Any) -> None:
                captured_init.append(kw)
                self._preset_voices: dict[str, Any] = {"Minh Quân": {"description": "nano"}}
                self.saved_paths: list[str] = []

            def infer(self, text: str, **kw: Any) -> np.ndarray:
                return np.linspace(-0.5, 0.5, 240, dtype=np.float32)

            def infer_stream(self, text: str, **kw: Any) -> Any:
                yield np.full(120, 0.25, dtype=np.float32)
                yield np.full(120, 0.25, dtype=np.float32)

            def save_voices(self, path: str) -> None:
                self.saved_paths.append(path)
                Path(path).write_text(json.dumps({"presets": {}}), encoding="utf-8")

            def close(self) -> None:
                pass

        voices_dir = tmp_path / "voices"
        voices_dir.mkdir()
        write_asset(
            voices_dir / "voices_nano.json",
            {
                "NanoVoice": {
                    "speaker_emb": [0.1, 0.2],
                    "style": [[0.5, -0.5]],
                }
            },
        )
        engine = TTSEngine(
            mode="v3nano",
            factory=FakeNanoTts,
            voices_dir=voices_dir,
            threads=4,
            model_repo="owner/should-not-pass-turbo-repo",
        )
        wav = engine.infer("Xin chào")
        assert captured_init == [{"mode": "v3nano", "threads": 4}]
        assert engine.sample_rate == 48_000
        # 240 samples @ 24 kHz resampled 2× → ~479 samples @ 48 kHz.
        assert 475 <= wav.size <= 482
        assert "NanoVoice" in engine._tts._preset_voices
        assert engine._tts._preset_voices["NanoVoice"]["style"].dtype == np.float32

        persisted = engine.persist_voices()
        assert persisted.name == "voices_nano.json"

        provider = VieNeuProvider(engine, profile=VIENEU_NANO)
        providers = EngineProviders(by_profile={VIENEU_NANO: provider}, default=provider)
        ctx = context_for(
            VIENEU_NANO,
            voice_id="Minh Quân",
            generation=GenerationSettings(speed=1.0),
        )
        chunks = list(providers.provider_for(ctx).infer_stream("Xin chào", context=ctx))
        total_samples = sum(c.size for c in chunks)
        assert 475 <= total_samples <= 482

    def test_phoneme_dict_forwarding_turbo_and_provider(self) -> None:
        from vienetts_app.core.synthesis_context import GenerationSettings, context_for

        calls: list[dict[str, Any]] = []

        class PhonemeFake(FakeVieneu):
            def infer(self, text: str, **kw: Any) -> np.ndarray:
                calls.append({"op": "infer", "kw": dict(kw)})
                return np.zeros(480, dtype=np.float32)

            def infer_stream(self, text: str, **kw: Any) -> Any:
                calls.append({"op": "stream", "kw": dict(kw)})
                yield np.zeros(480, dtype=np.float32)

        engine = TTSEngine(factory=PhonemeFake, phoneme_dict={"NVIDIA": "ɛn vˈiː dˈiː ə"})
        engine.infer("NVIDIA")
        assert calls[-1]["kw"]["phoneme_dict"] == {"NVIDIA": "ɛn vˈiː dˈiː ə"}

        # Context-level phoneme_dict overrides engine default on VieNeuProvider.
        provider = VieNeuProvider(engine)
        ctx = context_for(
            VIENEU,
            voice_id="Hải Đăng",
            generation=GenerationSettings(phoneme_dict={"API": "eɪ piː aɪ"}),
        )
        list(provider.infer_stream("API", context=ctx, voice="Hải Đăng"))
        assert calls[-1]["kw"]["phoneme_dict"] == {"API": "eɪ piː aɪ"}
