"""Single-video and batch processing pipeline for Volcengine VOD cleaner."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlparse

from .vod_client import VolcengineVodClient

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".flv", ".webm", ".m4v"}


@dataclass
class VideoJobReport:
    source: str
    status: str
    vid: str | None = None
    run_id: str | None = None
    output_path: str | None = None
    cleaned_remote: bool = False
    elapsed_seconds: float = 0.0
    error: str | None = None


def collect_inputs(input_target: str) -> list[str]:
    """Resolve a single URL, a single local video file, or a directory of video files."""
    parsed = urlparse(input_target)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return [input_target]

    path = Path(input_target)
    if path.is_file():
        return [str(path)]
    if path.is_dir():
        files = sorted(
            str(p)
            for p in path.rglob("*")
            if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
        )
        return files
    raise FileNotFoundError(f"输入路径不存在: {input_target}")


def derive_output_path(source: str, output_dir: Path, index: int) -> Path:
    """Compute a clean local output filename for a video source."""
    parsed = urlparse(source)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        stem = Path(parsed.path).stem or f"video_{index + 1}"
        suffix = Path(parsed.path).suffix or ".mp4"
    else:
        p = Path(source)
        stem = p.stem
        suffix = p.suffix or ".mp4"
    return output_dir / f"{stem}_cleaned{suffix}"


def process_single_video(
    client: VolcengineVodClient,
    source: str,
    output_path: Path,
    *,
    cleanup_remote: bool = True,
) -> VideoJobReport:
    """Upload, run VOD subtitle erasure + vocal isolation workflow, download, and optionally clean up."""
    start = time.monotonic()
    vid: str | None = None
    run_id: str | None = None
    cleaned_remote = False
    try:
        vid = client.upload_video(source)
        run_id = client.start_cleaning_workflow(vid)
        exec_result = client.wait_for_workflow(run_id)
        if not exec_result.download_url:
            raise RuntimeError(f"工作流完成但未解析到成品视频下载地址 (RunId={run_id})")
        saved_path = client.download_file(exec_result.download_url, output_path)
        if cleanup_remote and vid:
            try:
                client.delete_media(vid)
                cleaned_remote = True
            except Exception:
                cleaned_remote = False
        return VideoJobReport(
            source=source,
            status="success",
            vid=vid,
            run_id=run_id,
            output_path=str(saved_path),
            cleaned_remote=cleaned_remote,
            elapsed_seconds=round(time.monotonic() - start, 2),
        )
    except Exception as exc:
        return VideoJobReport(
            source=source,
            status="failed",
            vid=vid,
            run_id=run_id,
            output_path=None,
            cleaned_remote=cleaned_remote,
            elapsed_seconds=round(time.monotonic() - start, 2),
            error=str(exc),
        )


def run_batch(
    client: VolcengineVodClient,
    input_target: str,
    output_dir: Path,
    *,
    cleanup_remote: bool = True,
    report_path: Path | None = None,
) -> list[VideoJobReport]:
    """Process one video or a directory of videos and optionally write a JSON report."""
    sources = collect_inputs(input_target)
    output_dir.mkdir(parents=True, exist_ok=True)
    reports: list[VideoJobReport] = []
    for idx, src in enumerate(sources):
        out_file = derive_output_path(src, output_dir, idx)
        report = process_single_video(
            client,
            src,
            out_file,
            cleanup_remote=cleanup_remote,
        )
        reports.append(report)

    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps([asdict(r) for r in reports], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return reports
