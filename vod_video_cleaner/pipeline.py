"""Single-video and batch processing pipeline for Volcengine VOD cleaner."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from .vod_client import VolcengineVodClient

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".flv", ".webm", ".m4v"}


@dataclass
class VideoJobReport:
    source: str
    status: str
    vid: str | None = None
    output_vid: str | None = None
    run_id: str | None = None
    output_path: str | None = None
    cleaned_remote: bool = False
    cleaned_vids: list[str] = field(default_factory=list)
    cleaned_file_names: list[str] = field(default_factory=list)
    failed_cleanup_file_names: list[str] = field(default_factory=list)
    erase_area_count: int = 0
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


def derive_output_path(
    source: str,
    output_dir: Path,
    index: int,
    *,
    input_root: Path | None = None,
    used_paths: set[Path] | None = None,
) -> Path:
    """Compute a collision-free local output path for a video source.

    When processing a directory (`input_root`), preserves the relative subdirectory structure
    under `output_dir` so `a/clip.mp4` and `b/clip.mp4` map to `output_dir/a/clip_cleaned.mp4`
    and `output_dir/b/clip_cleaned.mp4`. If a collision still occurs within the batch, appends
    a deterministic numeric suffix (`_2`, `_3`, ...).
    """
    parsed = urlparse(source)
    rel_parent = Path()
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        stem = Path(parsed.path).stem or f"video_{index + 1}"
        suffix = Path(parsed.path).suffix or ".mp4"
    else:
        p = Path(source)
        stem = p.stem
        suffix = p.suffix or ".mp4"
        if input_root is not None and input_root.is_dir():
            try:
                rel_parent = p.resolve().relative_to(input_root.resolve()).parent
            except ValueError:
                rel_parent = Path()

    target_dir = output_dir / rel_parent
    candidate = target_dir / f"{stem}_cleaned{suffix}"

    if used_paths is not None:
        counter = 2
        while candidate.resolve() in used_paths:
            candidate = target_dir / f"{stem}_cleaned_{counter}{suffix}"
            counter += 1
        used_paths.add(candidate.resolve())

    return candidate


def process_single_video(
    client: VolcengineVodClient,
    source: str,
    output_path: Path,
    *,
    cleanup_remote: bool = True,
) -> VideoJobReport:
    """Upload, run VOD subtitle erasure + vocal isolation pipeline, download, and clean up.

    When `cleanup_remote=True`, temporary uploaded source and intermediate VOD media (both
    Vid-backed assets and FileName-only TOS artifacts) are cleaned up in a `finally` block
    so failed runs do not leak cloud storage.
    """
    start = time.monotonic()
    vid: str | None = None
    output_vid: str | None = None
    run_id: str | None = None
    erase_area_count = 0
    temp_vids: list[str] = []
    temp_file_names: list[str] = []
    cleaned_remote = False
    cleaned_vids: list[str] = []
    cleaned_file_names: list[str] = []
    failed_cleanup_file_names: list[str] = []
    saved_path: Path | None = None
    error_message: str | None = None

    def _track_temp_vid(candidate: str) -> None:
        if candidate and candidate not in temp_vids:
            temp_vids.append(candidate)

    def _track_temp_file_name(candidate: str) -> None:
        if candidate and candidate not in temp_file_names:
            temp_file_names.append(candidate)

    try:
        vid = client.upload_video(source)
        _track_temp_vid(vid)

        exec_result = client.run_cleaning_pipeline(
            vid,
            on_intermediate_vid=_track_temp_vid,
            on_intermediate_file_name=_track_temp_file_name,
        )
        run_id = exec_result.run_id
        output_vid = exec_result.output_vid
        erase_area_count = len(exec_result.erase_areas)
        for inter_vid in exec_result.intermediate_vids:
            _track_temp_vid(inter_vid)
        for inter_file in exec_result.intermediate_file_names:
            _track_temp_file_name(inter_file)

        if not exec_result.download_url:
            raise RuntimeError(f"工作流完成但未解析到成品视频下载地址 (RunId={run_id})")

        saved_path = client.download_file(exec_result.download_url, output_path)
    except Exception as exc:
        error_message = str(exc)
    finally:
        if cleanup_remote and (temp_vids or temp_file_names):
            vids_ok = True
            files_ok = True
            if temp_vids:
                try:
                    client.delete_media(temp_vids)
                    cleaned_vids = list(temp_vids)
                except Exception:
                    vids_ok = False
            if temp_file_names:
                try:
                    deleted_files, failed_files = client.delete_media_tos_files(temp_file_names)
                    cleaned_file_names = list(deleted_files)
                    failed_cleanup_file_names = list(failed_files)
                    if failed_cleanup_file_names:
                        files_ok = False
                except Exception:
                    failed_cleanup_file_names = list(temp_file_names)
                    files_ok = False
            cleaned_remote = vids_ok and files_ok

    elapsed = round(time.monotonic() - start, 2)
    if error_message is None and saved_path is not None:
        return VideoJobReport(
            source=source,
            status="success",
            vid=vid,
            output_vid=output_vid,
            run_id=run_id,
            output_path=str(saved_path),
            cleaned_remote=cleaned_remote,
            cleaned_vids=cleaned_vids,
            cleaned_file_names=cleaned_file_names,
            failed_cleanup_file_names=failed_cleanup_file_names,
            erase_area_count=erase_area_count,
            elapsed_seconds=elapsed,
        )

    return VideoJobReport(
        source=source,
        status="failed",
        vid=vid,
        output_vid=output_vid,
        run_id=run_id,
        output_path=None,
        cleaned_remote=cleaned_remote,
        cleaned_vids=cleaned_vids,
        cleaned_file_names=cleaned_file_names,
        failed_cleanup_file_names=failed_cleanup_file_names,
        erase_area_count=erase_area_count,
        elapsed_seconds=elapsed,
        error=error_message or "未知错误",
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
    parsed = urlparse(input_target)
    input_root = (
        None
        if (parsed.scheme in {"http", "https"} and parsed.netloc)
        else (Path(input_target) if Path(input_target).is_dir() else None)
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    used_paths: set[Path] = set()
    reports: list[VideoJobReport] = []
    for idx, src in enumerate(sources):
        out_file = derive_output_path(
            src,
            output_dir,
            idx,
            input_root=input_root,
            used_paths=used_paths,
        )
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
