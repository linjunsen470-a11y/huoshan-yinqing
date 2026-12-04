"""Unit and VOD SDK contract tests for vod_video_cleaner."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from vod_video_cleaner.cli import main
from vod_video_cleaner.config import VodConfig
from vod_video_cleaner.pipeline import (
    collect_inputs,
    derive_output_path,
    process_single_video,
    run_batch,
)
from vod_video_cleaner.vod_client import (
    COMPILE_VIDEO_AUDIO_WORKFLOW_ID,
    EXTRA_VOD_API_SPECS,
    EnvironmentCheckResult,
    ExecutionResult,
    VodClientError,
    VolcengineVodClient,
)


class StrictFakeVodService:
    """Fake VodService enforcing official volc-sdk-python api_info & HTTP verb contracts."""

    # Mirrors volcengine.vod.VodServiceConfig.get_api_info() + EXTRA_VOD_API_SPECS
    EXPECTED_CALL_STYLE = {
        "GetSpaceDetail": "GET",
        "UploadMediaByUrl": "FORM",
        "QueryUploadTaskInfo": "GET",
        "StartWorkflow": "GET",
        "GetWorkflowExecution": "GET",
        "GetWorkflowExecutionResult": "GET",
        "GetPlayInfo": "GET",
        "DeleteMedia": "GET",
        "AsyncVCreativeTask": "JSON",
        "GetVCreativeTaskResult": "GET",
        "StartExecution": "JSON",
        "GetExecution": "GET",
    }

    def __init__(self, handlers: dict[str, Any]) -> None:
        self.api_info: dict[str, Any] = {
            k: object() for k in self.EXPECTED_CALL_STYLE
        }
        self.handlers = handlers
        self.calls: list[tuple[str, str, dict[str, Any], Any]] = []

    def _dispatch(self, style: str, action: str, params: dict[str, Any], payload: Any) -> str:
        if action not in self.api_info:
            raise Exception("no such api")
        expected = self.EXPECTED_CALL_STYLE.get(action)
        if expected != style:
            raise AssertionError(
                f"Action {action} called via {style}, expected {expected}"
            )
        self.calls.append((style, action, dict(params), payload))
        handler = self.handlers[action]
        resp = handler(params, payload) if callable(handler) else handler
        return json.dumps(resp)

    def get(self, action: str, params: dict[str, Any]) -> str:
        return self._dispatch("GET", action, params, None)

    def post(self, action: str, params: dict[str, Any], form: dict[str, Any]) -> str:
        return self._dispatch("FORM", action, params, form)

    def json(self, action: str, params: dict[str, Any], body: str) -> str:
        return self._dispatch("JSON", action, params, json.loads(body))


class TestVodConfig(unittest.TestCase):
    def test_validate_missing_env(self) -> None:
        cfg = VodConfig(access_key="", secret_key="", space_name="")
        errors = cfg.validate()
        self.assertEqual(len(errors), 3)

    def test_from_env_and_override(self) -> None:
        with patch.dict(
            os.environ,
            {
                "VOLC_ACCESSKEY": "ak_test",
                "VOLC_SECRETKEY": "sk_test",
                "VOD_SPACE_NAME": "space_demo",
                "VOD_WORKFLOW_TEMPLATE_ID": "tpl_default",
            },
            clear=False,
        ):
            cfg = VodConfig.from_env(template_id_override="tpl_override")
            self.assertEqual(cfg.access_key, "ak_test")
            self.assertEqual(cfg.secret_key, "sk_test")
            self.assertEqual(cfg.space_name, "space_demo")
            self.assertEqual(cfg.workflow_template_id, "tpl_override")
            self.assertEqual(cfg.validate(), [])


class TestVodClientContracts(unittest.TestCase):
    def _make_config(self, template_id: str = "") -> VodConfig:
        return VodConfig(
            access_key="ak",
            secret_key="sk",
            space_name="demo-space",
            region="cn-north-1",
            workflow_template_id=template_id,
            poll_interval=1,
            poll_timeout=30,
        )

    def test_register_extra_apis_registers_2025_actions(self) -> None:
        class DummyApiInfo:
            def __init__(self, method, path, query, form, header):
                self.method = method
                self.path = path
                self.query = query

        fake_service = MagicMock()
        fake_service.api_info = {"StartWorkflow": object()}
        with patch.dict(
            "sys.modules",
            {"volcengine": MagicMock(), "volcengine.ApiInfo": MagicMock(ApiInfo=DummyApiInfo)},
        ):
            VolcengineVodClient.register_extra_apis(fake_service)

        for action, (method, path, query) in EXTRA_VOD_API_SPECS.items():
            self.assertIn(action, fake_service.api_info)
            info = fake_service.api_info[action]
            self.assertEqual(info.method, method)
            self.assertEqual(info.path, path)
            self.assertEqual(info.query, query)

    def test_upload_by_url_uses_form_post_and_polls_get(self) -> None:
        fake_service = StrictFakeVodService(
            {
                "UploadMediaByUrl": {
                    "ResponseMetadata": {},
                    "Result": {"Data": [{"JobId": "job_url_1"}]},
                },
                "QueryUploadTaskInfo": {
                    "ResponseMetadata": {},
                    "Result": {
                        "Data": {
                            "MediaInfoList": [
                                {"State": "success", "Vid": "vid_from_url"}
                            ]
                        }
                    },
                },
            }
        )
        client = VolcengineVodClient(self._make_config())
        client._service = fake_service

        vid = client.upload_video("https://cdn.example.com/videos/demo.mp4")
        self.assertEqual(vid, "vid_from_url")

        self.assertEqual(fake_service.calls[0][0], "FORM")
        self.assertEqual(fake_service.calls[0][1], "UploadMediaByUrl")
        form_sent = fake_service.calls[0][3]
        self.assertEqual(form_sent["SpaceName"], "demo-space")
        url_sets = json.loads(form_sent["URLSets"])
        self.assertEqual(
            url_sets,
            [{"SourceUrl": "https://cdn.example.com/videos/demo.mp4", "FileExtension": ".mp4"}],
        )
        self.assertEqual(fake_service.calls[1][0], "GET")
        self.assertEqual(fake_service.calls[1][1], "QueryUploadTaskInfo")

    def test_template_workflow_uses_get_start_workflow(self) -> None:
        fake_service = StrictFakeVodService(
            {
                "StartWorkflow": {
                    "ResponseMetadata": {},
                    "Result": {"RunId": "wf_run_1"},
                },
                "GetWorkflowExecution": {
                    "ResponseMetadata": {},
                    "Result": {"Status": "Success", "Vid": "vid_out_tpl"},
                },
                "GetWorkflowExecutionResult": {
                    "ResponseMetadata": {},
                    "Result": {"Vid": "vid_out_tpl"},
                },
                "GetPlayInfo": {
                    "ResponseMetadata": {},
                    "Result": {
                        "PlayInfoList": [{"MainPlayUrl": "https://play.example/tpl_out.mp4"}]
                    },
                },
            }
        )
        client = VolcengineVodClient(self._make_config(template_id="tpl_999"))
        client._service = fake_service

        res = client.run_cleaning_pipeline("vid_src_1")
        self.assertEqual(res.run_id, "wf_run_1")
        self.assertEqual(res.download_url, "https://play.example/tpl_out.mp4")

        self.assertEqual(fake_service.calls[0][0], "GET")
        self.assertEqual(fake_service.calls[0][1], "StartWorkflow")
        self.assertEqual(
            fake_service.calls[0][2],
            {"Vid": "vid_src_1", "TemplateId": "tpl_999"},
        )

    def test_default_pipeline_runs_erase_voice_separation_and_cloud_mux(self) -> None:
        start_exec_calls: list[dict[str, Any]] = []

        def handle_start_exec(_params: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
            start_exec_calls.append(body)
            task_type = body["Operation"]["Task"]["Type"]
            return {
                "ResponseMetadata": {},
                "Result": {"RunId": f"run_{task_type.lower()}"},
            }

        def handle_get_exec(params: dict[str, Any], _payload: Any) -> dict[str, Any]:
            run_id = params["RunId"]
            if run_id == "run_erase":
                return {
                    "ResponseMetadata": {},
                    "Result": {
                        "Status": "Success",
                        "Output": {
                            "Task": {
                                "Erase": {
                                    "File": {"Vid": "vid_erased_1", "FileName": "erased.mp4"},
                                    "Info": {
                                        "Width": 1920,
                                        "Height": 1080,
                                        "Areas": [{"Start": 0.0, "End": 5.0}],
                                    },
                                }
                            }
                        },
                    },
                }
            if run_id == "run_audioextract":
                return {
                    "ResponseMetadata": {},
                    "Result": {
                        "Status": "Success",
                        "Output": {
                            "Task": {
                                "AudioExtract": {
                                    "Voice": {"Vid": "vid_voice_1", "FileName": "voice.m4a"},
                                    "Background": {"Vid": "vid_bgm_1", "FileName": "bgm.m4a"},
                                }
                            }
                        },
                    },
                }
            raise AssertionError(f"Unexpected RunId: {run_id}")

        fake_service = StrictFakeVodService(
            {
                "StartExecution": handle_start_exec,
                "GetExecution": handle_get_exec,
                "AsyncVCreativeTask": {
                    "ResponseMetadata": {},
                    "Result": {
                        "VCreativeId": "vc_mux_1",
                        "BaseResp": {"StatusCode": 0, "StatusMessage": "success"},
                    },
                },
                "GetVCreativeTaskResult": {
                    "ResponseMetadata": {},
                    "Result": {
                        "Status": "success",
                        "OutputJson": json.dumps({"vid": "vid_final_1"}),
                    },
                },
                "GetPlayInfo": {
                    "ResponseMetadata": {},
                    "Result": {
                        "PlayInfoList": [{"MainPlayUrl": "https://play.example/final.mp4"}]
                    },
                },
            }
        )
        client = VolcengineVodClient(self._make_config(template_id=""))
        client._service = fake_service

        tracked_intermediates: list[str] = []
        res = client.run_cleaning_pipeline(
            "vid_src_1", on_intermediate_vid=tracked_intermediates.append
        )

        self.assertEqual(res.status, "Success")
        self.assertEqual(res.output_vid, "vid_final_1")
        self.assertEqual(res.download_url, "https://play.example/final.mp4")
        self.assertEqual(res.erase_run_id, "run_erase")
        self.assertEqual(res.voice_run_id, "run_audioextract")
        self.assertEqual(res.mux_task_id, "vc_mux_1")
        self.assertEqual(len(res.erase_areas), 1)
        self.assertEqual(
            set(tracked_intermediates),
            {"vid_erased_1", "vid_voice_1", "vid_bgm_1"},
        )

        # Verify exact StartExecution payloads
        self.assertEqual(len(start_exec_calls), 2)
        self.assertEqual(start_exec_calls[0]["Operation"]["Task"]["Type"], "Erase")
        self.assertEqual(
            start_exec_calls[0]["Operation"]["Task"]["Erase"]["Auto"]["Type"], "Subtitle"
        )
        self.assertEqual(start_exec_calls[1]["Operation"]["Task"]["Type"], "AudioExtract")
        self.assertTrue(start_exec_calls[1]["Operation"]["Task"]["AudioExtract"]["Voice"])

        # Verify AsyncVCreativeTask mux payload
        mux_call = [c for c in fake_service.calls if c[1] == "AsyncVCreativeTask"][0]
        self.assertEqual(mux_call[0], "JSON")
        self.assertEqual(mux_call[3]["WorkflowId"], COMPILE_VIDEO_AUDIO_WORKFLOW_ID)
        self.assertEqual(mux_call[3]["ParamObj"]["video"], "vid://vid_erased_1")
        self.assertEqual(mux_call[3]["ParamObj"]["audio"], "vid://vid_voice_1")
        self.assertFalse(mux_call[3]["ParamObj"]["is_audio_reserve"])


class TestPipeline(unittest.TestCase):
    def test_collect_inputs_url_and_directory(self) -> None:
        url = "https://example.com/demo.mp4"
        self.assertEqual(collect_inputs(url), [url])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.mp4").write_bytes(b"fake")
            (root / "b.mov").write_bytes(b"fake")
            (root / "note.txt").write_text("ignore", encoding="utf-8")
            files = collect_inputs(str(root))
            self.assertEqual(len(files), 2)
            self.assertTrue(files[0].endswith("a.mp4"))
            self.assertTrue(files[1].endswith("b.mov"))

    def test_derive_output_path_preserves_subdirs_and_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "in"
            out_dir = Path(tmp) / "out"
            (root / "a").mkdir(parents=True)
            (root / "b").mkdir(parents=True)
            f1 = root / "a" / "clip.mp4"
            f2 = root / "b" / "clip.mp4"
            f1.write_bytes(b"1")
            f2.write_bytes(b"2")

            used: set[Path] = set()
            o1 = derive_output_path(str(f1), out_dir, 0, input_root=root, used_paths=used)
            o2 = derive_output_path(str(f2), out_dir, 1, input_root=root, used_paths=used)
            self.assertEqual(o1, out_dir / "a" / "clip_cleaned.mp4")
            self.assertEqual(o2, out_dir / "b" / "clip_cleaned.mp4")
            self.assertNotEqual(o1, o2)

            # Even flat URL collisions are deduplicated
            used_urls: set[Path] = set()
            u1 = derive_output_path(
                "https://cdn1.example.com/v/sample.mp4", out_dir, 0, used_paths=used_urls
            )
            u2 = derive_output_path(
                "https://cdn2.example.com/v/sample.mp4", out_dir, 1, used_paths=used_urls
            )
            self.assertEqual(u1, out_dir / "sample_cleaned.mp4")
            self.assertEqual(u2, out_dir / "sample_cleaned_2.mp4")

    def test_run_batch_preserves_duplicate_basenames_and_cleans_remote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            in_dir = root / "in"
            out_dir = root / "out"
            (in_dir / "a").mkdir(parents=True)
            (in_dir / "b").mkdir(parents=True)
            (in_dir / "a" / "clip.mp4").write_bytes(b"video_a")
            (in_dir / "b" / "clip.mp4").write_bytes(b"video_b")
            report_file = root / "report.json"

            mock_client = MagicMock()
            mock_client.upload_video.side_effect = ["vid_a", "vid_b"]
            mock_client.run_cleaning_pipeline.side_effect = [
                ExecutionResult(
                    run_id="run_a",
                    status="Success",
                    output_vid="out_vid_a",
                    download_url="https://dl/a.mp4",
                    intermediate_vids=["inter_a1", "inter_a2"],
                ),
                ExecutionResult(
                    run_id="run_b",
                    status="Success",
                    output_vid="out_vid_b",
                    download_url="https://dl/b.mp4",
                    intermediate_vids=["inter_b1"],
                ),
            ]

            def fake_download(url: str, dst: Path) -> Path:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(f"cleaned:{url}".encode("utf-8"))
                return dst

            mock_client.download_file.side_effect = fake_download

            reports = run_batch(
                mock_client,
                str(in_dir),
                out_dir,
                cleanup_remote=True,
                report_path=report_file,
            )

            self.assertEqual(len(reports), 2)
            self.assertTrue(all(r.status == "success" for r in reports))
            self.assertTrue(all(r.cleaned_remote for r in reports))
            p_a = Path(reports[0].output_path or "")
            p_b = Path(reports[1].output_path or "")
            self.assertNotEqual(p_a, p_b)
            self.assertEqual(p_a.read_bytes(), b"cleaned:https://dl/a.mp4")
            self.assertEqual(p_b.read_bytes(), b"cleaned:https://dl/b.mp4")

            # Verify source + intermediate vids were cleaned up
            self.assertEqual(mock_client.delete_media.call_count, 2)
            first_cleanup = mock_client.delete_media.call_args_list[0].args[0]
            self.assertEqual(first_cleanup, ["vid_a", "inter_a1", "inter_a2"])

            self.assertTrue(report_file.is_file())
            saved = json.loads(report_file.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 2)

    def test_cleanup_still_runs_when_processing_fails_after_upload(self) -> None:
        mock_client = MagicMock()
        mock_client.upload_video.return_value = "vid_leaked_source"

        def fail_midway(_vid: str, *, on_intermediate_vid=None) -> ExecutionResult:
            if on_intermediate_vid is not None:
                on_intermediate_vid("vid_partial_erased")
            raise VodClientError("simulated execution failure")

        mock_client.run_cleaning_pipeline.side_effect = fail_midway

        with tempfile.TemporaryDirectory() as tmp:
            report = process_single_video(
                mock_client,
                "/tmp/input.mp4",
                Path(tmp) / "input_cleaned.mp4",
                cleanup_remote=True,
            )

        self.assertEqual(report.status, "failed")
        self.assertEqual(report.vid, "vid_leaked_source")
        self.assertTrue(report.cleaned_remote)
        self.assertEqual(report.cleaned_vids, ["vid_leaked_source", "vid_partial_erased"])
        mock_client.delete_media.assert_called_once_with(
            ["vid_leaked_source", "vid_partial_erased"]
        )


class TestCliDryRun(unittest.TestCase):
    def test_cli_dry_run_ok(self) -> None:
        with patch("vod_video_cleaner.cli.VolcengineVodClient") as mock_cls:
            mock_cls.return_value.check_environment.return_value = EnvironmentCheckResult(
                ok=True,
                space_name="demo-space",
                region="cn-north-1",
                workflow_template_id="tpl-123",
                space_accessible=True,
                template_configured=True,
                messages=["VOD 空间校验通过"],
            )
            exit_code = main(["--dry-run"])
            self.assertEqual(exit_code, 0)


if __name__ == "__main__":
    unittest.main()
