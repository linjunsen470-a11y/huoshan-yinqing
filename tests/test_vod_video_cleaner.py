"""Unit tests for vod_video_cleaner."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from vod_video_cleaner.cli import main
from vod_video_cleaner.config import VodConfig
from vod_video_cleaner.pipeline import collect_inputs, derive_output_path, run_batch
from vod_video_cleaner.vod_client import EnvironmentCheckResult, ExecutionResult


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

    def test_derive_output_path(self) -> None:
        out_dir = Path("/tmp/out")
        self.assertEqual(
            derive_output_path("/data/clip.mp4", out_dir, 0),
            Path("/tmp/out/clip_cleaned.mp4"),
        )
        self.assertEqual(
            derive_output_path("https://cdn.example.com/v/sample.mov", out_dir, 1),
            Path("/tmp/out/sample_cleaned.mov"),
        )

    def test_run_batch_success_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            in_dir = root / "in"
            out_dir = root / "out"
            in_dir.mkdir()
            (in_dir / "clip1.mp4").write_bytes(b"video1")
            (in_dir / "clip2.mp4").write_bytes(b"video2")
            report_file = root / "report.json"

            mock_client = MagicMock()
            mock_client.upload_video.side_effect = ["vid_1", "vid_2"]
            mock_client.start_cleaning_workflow.side_effect = ["run_1", "run_2"]
            mock_client.wait_for_workflow.side_effect = [
                ExecutionResult(run_id="run_1", status="Success", download_url="https://dl/1.mp4"),
                ExecutionResult(run_id="run_2", status="Success", download_url="https://dl/2.mp4"),
            ]
            mock_client.download_file.side_effect = lambda url, dst: (
                dst.write_bytes(b"cleaned"),
                dst,
            )[1]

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
            self.assertEqual(mock_client.delete_media.call_count, 2)
            self.assertTrue(report_file.is_file())
            saved = json.loads(report_file.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 2)
            self.assertEqual(saved[0]["vid"], "vid_1")
            self.assertEqual(saved[1]["run_id"], "run_2")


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
