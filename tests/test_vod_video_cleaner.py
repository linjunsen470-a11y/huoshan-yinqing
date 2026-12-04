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
        "DeleteMediaTosFile": "FORM",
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
            poll_interval=0,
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

    def test_template_workflow_official_status_codes_and_verified_artifact(self) -> None:
        """Uses official GetWorkflowExecution Status='PendingStart' -> '0' and TranscodeInfos FileId."""
        poll_statuses = iter(["PendingStart", "Running", "0"])

        def handle_wf_exec(_params: dict[str, Any], _payload: Any) -> dict[str, Any]:
            return {
                "ResponseMetadata": {},
                "Result": {
                    "RunId": "wf_run_1",
                    "Vid": "vid_src_1",
                    "TemplateId": "tpl_999",
                    "SpaceName": "demo-space",
                    "Status": next(poll_statuses),
                },
            }

        fake_service = StrictFakeVodService(
            {
                "StartWorkflow": {
                    "ResponseMetadata": {},
                    "Result": {"RunId": "wf_run_1"},
                },
                "GetWorkflowExecution": handle_wf_exec,
                "GetWorkflowExecutionResult": {
                    "ResponseMetadata": {},
                    "Result": {
                        "Vid": "vid_src_1",
                        "RunId": "wf_run_1",
                        "SpaceName": "demo-space",
                        "TemplateId": "tpl_999",
                        "Status": "0",
                        "TranscodeInfos": [
                            {
                                "FileId": "file_audio_mp3",
                                "FileType": "audio",
                                "Format": "MP3",
                                "Encrypt": False,
                                "StoreUri": "tos-cn-v/audio.mp3",
                            },
                            {
                                "FileId": "file_video_hls",
                                "FileType": "video",
                                "Format": "HLS",
                                "Encrypt": False,
                                "StoreUri": "tos-cn-v/index.m3u8",
                            },
                            {
                                "FileId": "file_cleaned_1",
                                "FileType": "video",
                                "Format": "MP4",
                                "Encrypt": False,
                                "StoreUri": "tos-cn-v/cleaned_out.mp4",
                            },
                        ],
                    },
                },
                "GetPlayInfo": {
                    "ResponseMetadata": {},
                    "Result": {
                        "PlayInfoList": [
                            {
                                "FileId": "file_other_stream",
                                "FileType": "video",
                                "Format": "mp4",
                                "MainPlayUrl": "https://play.example/other.mp4",
                            },
                            {
                                "FileId": "file_cleaned_1",
                                "FileType": "video",
                                "Format": "mp4",
                                "MainPlayUrl": "https://play.example/tpl_cleaned.mp4",
                            },
                        ]
                    },
                },
            }
        )
        client = VolcengineVodClient(self._make_config(template_id="tpl_999"))
        client._service = fake_service

        res = client.run_cleaning_pipeline("vid_src_1")
        self.assertEqual(res.run_id, "wf_run_1")
        self.assertEqual(res.status, "0")
        self.assertEqual(res.output_file_id, "file_cleaned_1")
        self.assertEqual(res.download_url, "https://play.example/tpl_cleaned.mp4")

        # Verify StartWorkflow used GET query params
        self.assertEqual(fake_service.calls[0][0], "GET")
        self.assertEqual(fake_service.calls[0][1], "StartWorkflow")
        self.assertEqual(
            fake_service.calls[0][2],
            {"Vid": "vid_src_1", "TemplateId": "tpl_999"},
        )
        # Verify GetPlayInfo requested FileType="video" and NeedOriginal="0"
        play_call = [c for c in fake_service.calls if c[1] == "GetPlayInfo"][0]
        self.assertEqual(play_call[2]["FileType"], "video")
        self.assertEqual(play_call[2]["NeedOriginal"], "0")

    def test_template_workflow_rejects_audio_only_and_hls_playlist_outputs(self) -> None:
        """Template workflow must reject audio-only (MP3) and HLS (.m3u8) outputs."""
        # Case 1: Only MP3 audio in TranscodeInfos (and even if Format omitted in TranscodeInfos, rejected in PlayInfo)
        mp3_service = StrictFakeVodService(
            {
                "StartWorkflow": {"ResponseMetadata": {}, "Result": {"RunId": "wf_mp3"}},
                "GetWorkflowExecution": {
                    "ResponseMetadata": {},
                    "Result": {"RunId": "wf_mp3", "Vid": "vid_src_1", "Status": "0"},
                },
                "GetWorkflowExecutionResult": {
                    "ResponseMetadata": {},
                    "Result": {
                        "Vid": "vid_src_1",
                        "RunId": "wf_mp3",
                        "Status": "0",
                        "TranscodeInfos": [
                            {
                                "FileId": "file_mp3_only",
                                "FileType": "audio",
                                "Format": "MP3",
                                "StoreUri": "tos-cn-v/only.mp3",
                            }
                        ],
                    },
                },
            }
        )
        client = VolcengineVodClient(self._make_config(template_id="tpl_audio"))
        client._service = mp3_service
        with self.assertRaises(VodClientError):
            client.run_cleaning_pipeline("vid_src_1")

        # Case 2: Only HLS playlist in PlayInfoList (even if TranscodeInfos only listed mp4-like StoreUri)
        hls_service = StrictFakeVodService(
            {
                "StartWorkflow": {"ResponseMetadata": {}, "Result": {"RunId": "wf_hls"}},
                "GetWorkflowExecution": {
                    "ResponseMetadata": {},
                    "Result": {"RunId": "wf_hls", "Vid": "vid_src_1", "Status": "0"},
                },
                "GetWorkflowExecutionResult": {
                    "ResponseMetadata": {},
                    "Result": {
                        "Vid": "vid_src_1",
                        "RunId": "wf_hls",
                        "Status": "0",
                        "TranscodeInfos": [
                            {
                                "FileId": "file_hls_only",
                                "FileType": "video",
                                "Format": "MP4",
                            }
                        ],
                    },
                },
                "GetPlayInfo": {
                    "ResponseMetadata": {},
                    "Result": {
                        "PlayInfoList": [
                            {
                                "FileId": "file_hls_only",
                                "FileType": "video",
                                "Format": "hls",
                                "MainPlayUrl": "https://play.example/stream/index.m3u8",
                            }
                        ]
                    },
                },
            }
        )
        client._service = hls_service
        with self.assertRaises(VodClientError):
            client.run_cleaning_pipeline("vid_src_1")

        # Case 3: OutputUrl points to HLS index.m3u8 with no valid fallback -> rejected
        output_url_hls_service = StrictFakeVodService(
            {
                "StartWorkflow": {"ResponseMetadata": {}, "Result": {"RunId": "wf_url_hls"}},
                "GetWorkflowExecution": {
                    "ResponseMetadata": {},
                    "Result": {"RunId": "wf_url_hls", "Vid": "vid_src_1", "Status": "0"},
                },
                "GetWorkflowExecutionResult": {
                    "ResponseMetadata": {},
                    "Result": {
                        "Vid": "vid_src_1",
                        "RunId": "wf_url_hls",
                        "Status": "0",
                        "OutputUrl": "https://play.example/stream/index.m3u8",
                    },
                },
            }
        )
        client._service = output_url_hls_service
        with self.assertRaises(VodClientError):
            client.run_cleaning_pipeline("vid_src_1")

        # Case 4: Distinct OutputVid whose PlayInfoList has MP3 first, MP4 second -> selects MP4
        output_vid_mixed_service = StrictFakeVodService(
            {
                "StartWorkflow": {"ResponseMetadata": {}, "Result": {"RunId": "wf_outvid"}},
                "GetWorkflowExecution": {
                    "ResponseMetadata": {},
                    "Result": {"RunId": "wf_outvid", "Vid": "vid_src_1", "Status": "0"},
                },
                "GetWorkflowExecutionResult": {
                    "ResponseMetadata": {},
                    "Result": {
                        "Vid": "vid_src_1",
                        "OutputVid": "vid_new_out_1",
                        "RunId": "wf_outvid",
                        "Status": "0",
                        "OutputUrl": "https://play.example/stream/index.m3u8",
                    },
                },
                "GetPlayInfo": {
                    "ResponseMetadata": {},
                    "Result": {
                        "PlayInfoList": [
                            {
                                "FileId": "f_mp3",
                                "FileType": "audio",
                                "Format": "mp3",
                                "MainPlayUrl": "https://play.example/audio.mp3",
                            },
                            {
                                "FileId": "f_mp4",
                                "FileType": "video",
                                "Format": "mp4",
                                "MainPlayUrl": "https://play.example/video.mp4",
                            },
                        ]
                    },
                },
            }
        )
        client._service = output_vid_mixed_service
        mixed_res = client.run_cleaning_pipeline("vid_src_1")
        self.assertEqual(mixed_res.output_vid, "vid_new_out_1")
        self.assertEqual(mixed_res.download_url, "https://play.example/video.mp4")

    def test_template_workflow_numeric_failure_and_no_source_fallback(self) -> None:
        """Numeric error codes (1000-2999) fail immediately; missing artifact never downloads source."""
        # Case 1: server error code "1001"
        fail_service = StrictFakeVodService(
            {
                "StartWorkflow": {"ResponseMetadata": {}, "Result": {"RunId": "wf_err"}},
                "GetWorkflowExecution": {
                    "ResponseMetadata": {},
                    "Result": {"RunId": "wf_err", "Status": "1001"},
                },
            }
        )
        client = VolcengineVodClient(self._make_config(template_id="tpl_999"))
        client._service = fail_service
        with self.assertRaises(VodClientError) as ctx:
            client.run_cleaning_pipeline("vid_src_1")
        self.assertIn("1001", str(ctx.exception))

        # Case 2: Status="0" but only Snapshots (no OutputUrl / OutputVid / TranscodeInfos)
        no_out_service = StrictFakeVodService(
            {
                "StartWorkflow": {"ResponseMetadata": {}, "Result": {"RunId": "wf_snap"}},
                "GetWorkflowExecution": {
                    "ResponseMetadata": {},
                    "Result": {"RunId": "wf_snap", "Vid": "vid_src_1", "Status": "0"},
                },
                "GetWorkflowExecutionResult": {
                    "ResponseMetadata": {},
                    "Result": {
                        "Vid": "vid_src_1",
                        "RunId": "wf_snap",
                        "Status": "0",
                        "Snapshots": [{"Type": "Sample"}],
                    },
                },
            }
        )
        client._service = no_out_service
        with self.assertRaises(VodClientError) as ctx2:
            client.run_cleaning_pipeline("vid_src_1")
        self.assertIn("原片", str(ctx2.exception))
        # Must NOT have called GetPlayInfo on the source Vid
        self.assertFalse(any(c[1] == "GetPlayInfo" for c in no_out_service.calls))

    def test_default_pipeline_official_filename_voice_and_sequential_order(self) -> None:
        """Uses official AudioExtract response (FileName without Vid) and sequential Erase -> Voice."""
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
                        "RunId": "run_erase",
                        "Status": "Success",
                        "Output": {
                            "Type": "Task",
                            "Task": {
                                "Type": "Erase",
                                "Erase": {
                                    "File": {"Vid": "vid_erased_1", "FileName": "erased.mp4"},
                                    "Info": {
                                        "Width": 1920,
                                        "Height": 1080,
                                        "Areas": [{"Start": 0.0, "End": 5.0}],
                                    },
                                },
                            },
                        },
                    },
                }
            if run_id == "run_audioextract":
                # Exact official Volcengine vocal-background-audio-separation response shape:
                # Voice and Background contain FileName + Size, with NO Vid field.
                return {
                    "ResponseMetadata": {},
                    "Result": {
                        "RunId": "run_audioextract",
                        "Status": "Success",
                        "Output": {
                            "Type": "Task",
                            "Task": {
                                "Type": "AudioExtract",
                                "AudioExtract": {
                                    "Duration": 152.085,
                                    "Voice": {"Size": "2519064", "FileName": "speech.aac"},
                                    "Background": {"Size": "2845721", "FileName": "background.aac"},
                                },
                            },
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

        tracked_vids: list[str] = []
        tracked_files: list[str] = []
        res = client.run_cleaning_pipeline(
            "vid_src_1",
            on_intermediate_vid=tracked_vids.append,
            on_intermediate_file_name=tracked_files.append,
        )

        self.assertEqual(res.status, "Success")
        self.assertEqual(res.output_vid, "vid_final_1")
        self.assertEqual(res.download_url, "https://play.example/final.mp4")
        self.assertEqual(tracked_vids, ["vid_erased_1"])
        self.assertEqual(set(tracked_files), {"speech.aac", "background.aac"})

        # Verify Erase completed (GetExecution) BEFORE AudioExtract was submitted
        action_sequence = [c[1] for c in fake_service.calls]
        self.assertEqual(
            action_sequence[:4],
            ["StartExecution", "GetExecution", "StartExecution", "GetExecution"],
        )

        # Verify AsyncVCreativeTask muxes vid:// erased video with directurl:// speech.aac
        mux_call = [c for c in fake_service.calls if c[1] == "AsyncVCreativeTask"][0]
        self.assertEqual(mux_call[0], "JSON")
        self.assertEqual(mux_call[3]["WorkflowId"], COMPILE_VIDEO_AUDIO_WORKFLOW_ID)
        self.assertEqual(mux_call[3]["ParamObj"]["video"], "vid://vid_erased_1")
        self.assertEqual(mux_call[3]["ParamObj"]["audio"], "directurl://speech.aac")
        self.assertFalse(mux_call[3]["ParamObj"]["is_audio_reserve"])

    def test_default_pipeline_does_not_submit_voice_when_erase_fails(self) -> None:
        fake_service = StrictFakeVodService(
            {
                "StartExecution": {
                    "ResponseMetadata": {},
                    "Result": {"RunId": "run_erase_fail"},
                },
                "GetExecution": {
                    "ResponseMetadata": {},
                    "Result": {"RunId": "run_erase_fail", "Status": "Failed", "Code": "InternalError"},
                },
            }
        )
        client = VolcengineVodClient(self._make_config(template_id=""))
        client._service = fake_service

        with self.assertRaises(VodClientError):
            client.run_cleaning_pipeline("vid_src_1")

        start_calls = [c for c in fake_service.calls if c[1] == "StartExecution"]
        self.assertEqual(len(start_calls), 1)
        self.assertEqual(start_calls[0][3]["Operation"]["Task"]["Type"], "Erase")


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
            mock_client.delete_media_tos_files.side_effect = lambda files: (list(files), [])
            mock_client.run_cleaning_pipeline.side_effect = [
                ExecutionResult(
                    run_id="run_a",
                    status="Success",
                    output_vid="out_vid_a",
                    download_url="https://dl/a.mp4",
                    intermediate_vids=["inter_a1"],
                    intermediate_file_names=["speech_a.aac", "bgm_a.aac"],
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

            # Verify both Vid-based and FileName-based intermediates were cleaned up
            self.assertEqual(mock_client.delete_media.call_count, 2)
            self.assertEqual(
                mock_client.delete_media.call_args_list[0].args[0],
                ["vid_a", "inter_a1"],
            )
            mock_client.delete_media_tos_files.assert_called_once_with(
                ["speech_a.aac", "bgm_a.aac"]
            )
            self.assertTrue(report_file.is_file())
            saved = json.loads(report_file.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 2)

    def test_partial_tos_cleanup_failure_marks_cleaned_remote_false(self) -> None:
        """DeleteMediaTosFile Result.FailedFileNames marks cleaned_remote=False while keeping job success."""
        fake_service = StrictFakeVodService(
            {
                "DeleteMedia": {"ResponseMetadata": {}, "Result": {}},
                "DeleteMediaTosFile": {
                    "ResponseMetadata": {},
                    "Result": {"FailedFileNames": ["speech.aac"]},
                },
            }
        )
        cfg = VodConfig(
            access_key="ak",
            secret_key="sk",
            space_name="demo-space",
            poll_interval=0,
            poll_timeout=30,
        )
        client = VolcengineVodClient(cfg)
        client._service = fake_service

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "clip_cleaned.mp4"
            with patch.object(client, "upload_video", return_value="vid_src_1"), patch.object(
                client,
                "run_cleaning_pipeline",
                return_value=ExecutionResult(
                    run_id="r1",
                    status="Success",
                    output_vid="vid_final_1",
                    download_url="https://dl/final.mp4",
                    intermediate_vids=["vid_erased_1"],
                    intermediate_file_names=["speech.aac", "background.aac"],
                ),
            ), patch.object(
                client,
                "download_file",
                side_effect=lambda _u, dst: (dst.write_bytes(b"ok"), dst)[1],
            ):
                report = process_single_video(
                    client,
                    "/tmp/clip.mp4",
                    out_path,
                    cleanup_remote=True,
                )

        self.assertEqual(report.status, "success")
        self.assertFalse(report.cleaned_remote)
        self.assertEqual(report.cleaned_vids, ["vid_src_1", "vid_erased_1"])
        self.assertEqual(report.cleaned_file_names, ["background.aac"])
        self.assertEqual(report.failed_cleanup_file_names, ["speech.aac"])

    def test_cleanup_still_runs_when_processing_fails_after_upload(self) -> None:
        mock_client = MagicMock()
        mock_client.upload_video.return_value = "vid_leaked_source"
        mock_client.delete_media_tos_files.side_effect = lambda files: (list(files), [])

        def fail_midway(
            _vid: str,
            *,
            on_intermediate_vid=None,
            on_intermediate_file_name=None,
        ) -> ExecutionResult:
            if on_intermediate_vid is not None:
                on_intermediate_vid("vid_partial_erased")
            if on_intermediate_file_name is not None:
                on_intermediate_file_name("speech.aac")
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
        self.assertEqual(report.cleaned_file_names, ["speech.aac"])
        mock_client.delete_media.assert_called_once_with(
            ["vid_leaked_source", "vid_partial_erased"]
        )
        mock_client.delete_media_tos_files.assert_called_once_with(["speech.aac"])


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
