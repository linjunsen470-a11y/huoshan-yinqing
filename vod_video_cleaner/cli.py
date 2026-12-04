"""CLI entry point for Volcengine VOD subtitle erasure and vocal isolation."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .config import VodConfig
from .pipeline import run_batch
from .vod_client import VolcengineVodClient


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vod-video-cleaner",
        description=(
            "基于火山引擎视频点播（VOD）云端能力，自动完成视频字幕智能擦除"
            "与音频人声分离（去背景音乐/降噪），支持单视频与目录批量处理。"
        ),
    )
    parser.add_argument(
        "input",
        nargs="?",
        help="输入视频路径（单个文件或包含视频的目录）或公网视频 URL；--dry-run 模式下可省略。",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        default="./output",
        help="成品视频本地保存目录（默认: ./output）。",
    )
    parser.add_argument(
        "--template-id",
        default=None,
        help="覆盖环境变量 VOD_WORKFLOW_TEMPLATE_ID，指定已配置的 VOD 工作流模板 ID。",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅校验环境变量、VOD 空间连通性与工作流模板配置，不上传视频、不触发扣费任务。",
    )
    parser.add_argument(
        "--keep-remote",
        action="store_true",
        help="保留上传到 VOD 的临时原视频与中间产物（默认在任务结束后自动删除以节省存储费用）。",
    )
    parser.add_argument(
        "--report",
        default=None,
        help="将处理报告保存为 JSON 文件的路径（可选）。",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    config = VodConfig.from_env(template_id_override=args.template_id)
    client = VolcengineVodClient(config)

    if args.dry_run:
        check = client.check_environment()
        print("=== Volcengine VOD Dry-Run 校验结果 ===")
        print(f"Region:      {check.region}")
        print(f"SpaceName:   {check.space_name or '(未设置)'}")
        print(f"TemplateId:  {check.workflow_template_id or '(未设置，将使用 StartExecution 默认管线)'}")
        for msg in check.messages:
            print(f"- {msg}")
        return 0 if check.ok else 1

    errors = config.validate()
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 2

    if not args.input:
        parser.error("非 --dry-run 模式下必须提供 input（视频文件路径、目录或 URL）。")

    report_path = Path(args.report) if args.report else None
    reports = run_batch(
        client,
        args.input,
        Path(args.output_dir),
        cleanup_remote=not args.keep_remote,
        report_path=report_path,
    )

    if not reports:
        print("未找到可处理的视频文件。")
        return 0

    print("\n=== 处理报告 ===")
    failed = 0
    for r in reports:
        if r.status == "success":
            print(
                f"[OK]   {r.source}\n"
                f"       SourceVid={r.vid} | OutputVid={r.output_vid} | RunId={r.run_id} | "
                f"字幕框数={r.erase_area_count} | 耗时={r.elapsed_seconds}s | "
                f"已清理临时媒资={r.cleaned_remote}\n"
                f"       输出={r.output_path}"
            )
        else:
            failed += 1
            print(
                f"[FAIL] {r.source}\n"
                f"       SourceVid={r.vid} | RunId={r.run_id} | 耗时={r.elapsed_seconds}s | "
                f"已清理临时媒资={r.cleaned_remote}\n"
                f"       错误={r.error}"
            )

    if report_path:
        print(f"\nJSON 报告已写入: {report_path}")

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
