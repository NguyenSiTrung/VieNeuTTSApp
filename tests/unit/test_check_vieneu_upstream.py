"""Unit tests for scripts/check_vieneu_upstream.py and its GitHub Actions workflow."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml
from scripts import check_vieneu_upstream as mod

from vienetts_app.core import engine_profiles as ep
from vienetts_app.core.official_model_manifest import OFFICIAL_MODEL_MANIFEST

REPO_ROOT = Path(__file__).resolve().parents[2]


def _sample_pins() -> mod.LocalPins:
    return mod.LocalPins(
        sdk_version="3.8.6",
        turbo_repo="pnnbao-ump/VieNeu-TTS-v3-Turbo",
        turbo_revision="61b85e3d937fbbacb387714180e8182823512523",
        turbo_onnx_int8_hashes={
            "onnx_int8/vieneu_prefill.onnx": "c" * 64,
            "onnx_int8/vieneu_v3_heads.npz": "d" * 64,
        },
        codec_repo="OpenMOSS-Team/MOSS-Audio-Tokenizer-Nano-ONNX",
        codec_revision="ceff0d0749bfb3fa2d61149794ec6feef0d1e1ae",
        nano_repo="pnnbao-ump/VieNeu-TTS-v3-Nano",
        nano_revision="aba295eb96a6fa6003ebe417cc1f2802a7adc1dc",
    )


def _make_fetcher(responses: Mapping[str, Any]):
    def _fetch(url: str, _headers: Mapping[str, str] | None = None) -> Any:
        if url not in responses:
            raise AssertionError(f"Unexpected URL fetched: {url}")
        val = responses[url]
        if isinstance(val, Exception):
            raise val
        return val

    return _fetch


class TestReadLocalPins:
    def test_reads_real_repository_pins(self) -> None:
        pins = mod.read_local_pins(REPO_ROOT)
        assert pins.sdk_version == "3.8.6"
        assert pins.turbo_repo == OFFICIAL_MODEL_MANIFEST.backbone_repo
        assert pins.turbo_revision == OFFICIAL_MODEL_MANIFEST.backbone_revision
        assert pins.codec_repo == OFFICIAL_MODEL_MANIFEST.codec_repo
        assert pins.codec_revision == OFFICIAL_MODEL_MANIFEST.codec_revision
        assert pins.nano_revision == ep.VIENEU_NANO_REVISION
        assert len(pins.turbo_onnx_int8_hashes) == 7


class TestCheckUpstream:
    def test_up_to_date_reports_no_updates(self) -> None:
        pins = _sample_pins()
        fetcher = _make_fetcher(
            {
                mod.PYPI_URL: {
                    "info": {"version": "3.8.6"},
                    "releases": {"3.8.6": [{"upload_time_iso_8601": "2026-12-01T15:22:46Z"}]},
                },
                f"https://huggingface.co/api/models/{pins.turbo_repo}": {
                    "sha": pins.turbo_revision,
                    "lastModified": "2026-09-23T03:54:31Z",
                },
                f"https://huggingface.co/api/models/{pins.nano_repo}": {
                    "sha": pins.nano_revision,
                    "lastModified": "2026-09-05T05:58:31Z",
                },
                f"https://huggingface.co/api/models/{pins.codec_repo}": {
                    "sha": pins.codec_revision,
                    "lastModified": "2026-04-17T10:27:21Z",
                },
            }
        )
        report = mod.check_upstream(pins, fetcher=fetcher)
        assert report.has_updates is False
        assert report.new_sdk_releases == ()
        assert report.turbo_onnx_int8_changed == ()
        assert mod.decide_issue_action([], report).action == "none"

    def test_detects_sdk_and_turbo_onnx_weight_updates(self) -> None:
        pins = _sample_pins()
        new_turbo_sha = "1" * 40
        compare_url = (
            f"https://api.github.com/repos/{mod.UPSTREAM_GITHUB_REPO}/compare/v3.8.6...v3.9.0"
        )
        onnx_tree_url = (
            f"https://huggingface.co/api/models/{pins.turbo_repo}/tree/{new_turbo_sha}/onnx_int8"
        )
        fetcher = _make_fetcher(
            {
                mod.PYPI_URL: {
                    "info": {"version": "3.9.0"},
                    "releases": {
                        "3.8.6": [{"upload_time_iso_8601": "2026-12-01T15:22:46Z"}],
                        "3.8.7": [{"upload_time_iso_8601": "2026-12-05T10:00:00Z"}],
                        "3.9.0": [{"upload_time_iso_8601": "2026-12-08T08:00:00Z"}],
                        "3.9.1rc1": [{"upload_time_iso_8601": "2026-12-09T08:00:00Z"}],
                    },
                },
                compare_url: {
                    "commits": [
                        {
                            "sha": "abcdef123456",
                            "commit": {"message": "feat: faster ONNX decode\n\ndetails"},
                        }
                    ]
                },
                f"https://huggingface.co/api/models/{pins.turbo_repo}": {
                    "sha": new_turbo_sha,
                    "lastModified": "2026-12-08T07:00:00Z",
                },
                onnx_tree_url: [
                    {
                        "type": "file",
                        "path": "onnx_int8/vieneu_prefill.onnx",
                        "lfs": {"oid": "e" * 64},
                    },
                    {
                        "type": "file",
                        "path": "onnx_int8/vieneu_v3_heads.npz",
                        "lfs": {"oid": "d" * 64},
                    },
                ],
                f"https://huggingface.co/api/models/{pins.nano_repo}": {
                    "sha": pins.nano_revision,
                    "lastModified": "2026-09-05T05:58:31Z",
                },
                f"https://huggingface.co/api/models/{pins.codec_repo}": {
                    "sha": pins.codec_revision,
                    "lastModified": "2026-04-17T10:27:21Z",
                },
            }
        )
        report = mod.check_upstream(pins, fetcher=fetcher)
        assert report.has_updates is True
        assert report.component("vieneu").updated is True
        assert report.new_sdk_releases == ("3.8.7", "3.9.0")
        assert report.github_commits == ("`abcdef12` feat: faster ONNX decode",)
        assert report.component("turbo").updated is True
        assert report.turbo_onnx_int8_changed == ("onnx_int8/vieneu_prefill.onnx",)
        assert "1 file(s)" in report.component("turbo").note
        assert report.component("nano").updated is False
        assert report.component("codec").updated is False

        # 1. No open issue → create one tracking issue with state marker.
        plan_create = mod.decide_issue_action([], report)
        assert plan_create.action == "create"
        assert "vieneu 3.9.0" in plan_create.title
        assert f"<!-- vieneu-upstream-state: {report.state_marker} -->" in plan_create.body
        assert "onnx_int8/vieneu_prefill.onnx" in plan_create.body

        # 2. Same state already open → noop (no duplicate spam).
        open_same = [{"number": 42, "title": plan_create.title, "body": plan_create.body}]
        plan_noop = mod.decide_issue_action(open_same, report)
        assert plan_noop.action == "noop"
        assert plan_noop.issue_number == 42

        # 3. Even newer version while issue #42 is open → update body + comment delta.
        older_body = (
            "<!-- vieneu-upstream-state: "
            f"vieneu=3.8.7|turbo={new_turbo_sha[:12]}|nano={pins.nano_revision[:12]}"
            f"|codec={pins.codec_revision[:12]} -->\nold body"
        )
        plan_update = mod.decide_issue_action(
            [{"number": 42, "title": "old", "body": older_body}], report
        )
        assert plan_update.action == "update"
        assert plan_update.issue_number == 42
        assert "3.8.7" in plan_update.comment and "3.9.0" in plan_update.comment

    def test_github_compare_failure_is_non_fatal_warning(self) -> None:
        pins = _sample_pins()
        compare_url = (
            f"https://api.github.com/repos/{mod.UPSTREAM_GITHUB_REPO}/compare/v3.8.6...v3.8.10"
        )
        fetcher = _make_fetcher(
            {
                mod.PYPI_URL: {
                    "info": {"version": "3.8.10"},
                    "releases": {"3.8.10": [{"upload_time_iso_8601": "2026-12-10T00:00:00Z"}]},
                },
                compare_url: RuntimeError("rate limit"),
                f"https://huggingface.co/api/models/{pins.turbo_repo}": {
                    "sha": pins.turbo_revision,
                    "lastModified": "2026-09-23T03:54:31Z",
                },
                f"https://huggingface.co/api/models/{pins.nano_repo}": {
                    "sha": pins.nano_revision,
                    "lastModified": "2026-09-05T05:58:31Z",
                },
                f"https://huggingface.co/api/models/{pins.codec_repo}": {
                    "sha": pins.codec_revision,
                    "lastModified": "2026-04-17T10:27:21Z",
                },
            }
        )
        report = mod.check_upstream(pins, fetcher=fetcher)
        assert report.has_updates is True
        assert report.component("vieneu").upstream == "3.8.10"
        assert any("rate limit" in w for w in report.warnings)


class TestWorkflowContract:
    def test_weekly_workflow_schedule_permissions_and_script(self) -> None:
        wf_path = REPO_ROOT / ".github/workflows/vieneu-upstream-update.yml"
        data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        # PyYAML parses bare `on:` as boolean True.
        triggers = data[True]
        assert triggers["schedule"] == [{"cron": "0 9 * * 1"}]
        assert "workflow_dispatch" in triggers
        assert data["permissions"] == {"contents": "read", "issues": "write"}
        job = data["jobs"]["check"]
        assert job["timeout-minutes"] <= 15
        run_step = job["steps"][-1]["run"]
        assert "scripts/check_vieneu_upstream.py" in run_step
        assert "--sync-issue" in run_step
        assert "${{" not in run_step

    def test_fetch_json_rejects_non_https(self) -> None:
        with pytest.raises(ValueError, match="non-HTTPS"):
            mod.fetch_json("http://example.com/api")
