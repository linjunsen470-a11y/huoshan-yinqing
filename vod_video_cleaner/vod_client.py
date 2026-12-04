"""Volcengine VOD API client wrapper for subtitle erasure and vocal isolation."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import urlopen

from .config import VodConfig


class VodClientError(RuntimeError):
    """Raised when a Volcengine VOD API call fails."""


@dataclass
class EnvironmentCheckResult:
    ok: bool
    space_name: str
    region: str
    workflow_template_id: str
    space_accessible: bool
    template_configured: bool
    messages: list[str]


@dataclass
class ExecutionResult:
    run_id: str
    status: str
    output_vid: str | None = None
    download_url: str | None = None
    raw_result: dict[str, Any] | None = None


def _is_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


class VolcengineVodClient:
    """Thin wrapper over volcengine.vod.VodService."""

    def __init__(self, config: VodConfig) -> None:
        self.config = config
        self._service: Any = None

    def _get_service(self) -> Any:
        if self._service is not None:
            return self._service
        try:
            from volcengine.vod.VodService import VodService
        except ImportError as exc:
            raise VodClientError(
                "未安装 volcengine SDK，请先运行: pip install -r requirements.txt"
            ) from exc

        service = VodService(region=self.config.region)
        service.set_ak(self.config.access_key)
        service.set_sk(self.config.secret_key)
        self._service = service
        return service

    def _call_json(self, action: str, method: str = "GET", params: dict[str, Any] | None = None, body: dict[str, Any] | None = None) -> dict[str, Any]:
        service = self._get_service()
        params = params or {}
        if method.upper() == "POST":
            raw = service.json(action, params, json.dumps(body or {}))
        else:
            raw = service.get(action, params)
        data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        meta = data.get("ResponseMetadata", {})
        if "Error" in meta:
            err = meta["Error"]
            raise VodClientError(
                f"VOD API {action} 调用失败: [{err.get('Code')}] {err.get('Message')}"
            )
        return data

    def check_environment(self) -> EnvironmentCheckResult:
        """Dry-run check: verify credentials, VOD space connectivity, and workflow template."""
        messages: list[str] = []
        errors = self.config.validate()
        if errors:
            return EnvironmentCheckResult(
                ok=False,
                space_name=self.config.space_name,
                region=self.config.region,
                workflow_template_id=self.config.workflow_template_id,
                space_accessible=False,
                template_configured=bool(self.config.workflow_template_id),
                messages=errors,
            )

        space_accessible = False
        try:
            self._call_json(
                "GetSpaceDetail",
                method="GET",
                params={"SpaceName": self.config.space_name},
            )
            space_accessible = True
            messages.append(f"VOD 空间 `{self.config.space_name}` 连通性校验通过。")
        except VodClientError as exc:
            messages.append(f"VOD 空间校验失败: {exc}")

        template_configured = bool(self.config.workflow_template_id)
        if template_configured:
            messages.append(
                f"将复用已配置的工作流模板 ID: `{self.config.workflow_template_id}`。"
            )
        else:
            messages.append(
                "未配置 VOD_WORKFLOW_TEMPLATE_ID，实际执行时将使用 VOD StartExecution "
                "自动编排「智能擦除（去字幕）+ 人声分离」流水线。"
            )

        return EnvironmentCheckResult(
            ok=space_accessible,
            space_name=self.config.space_name,
            region=self.config.region,
            workflow_template_id=self.config.workflow_template_id,
            space_accessible=space_accessible,
            template_configured=template_configured,
            messages=messages,
        )

    def upload_video(self, source: str) -> str:
        """Upload a local video file or remote URL to VOD and return its Vid."""
        if _is_url(source):
            return self._upload_by_url(source)
        return self._upload_local_file(Path(source))

    def _upload_local_file(self, file_path: Path) -> str:
        if not file_path.is_file():
            raise VodClientError(f"本地视频文件不存在: {file_path}")

        service = self._get_service()
        from volcengine.vod.models.request.request_vod_pb2 import VodUploadMediaRequest

        req = VodUploadMediaRequest()
        req.SpaceName = self.config.space_name
        req.FilePath = str(file_path.resolve())
        req.FileExtension = file_path.suffix or ".mp4"
        resp = service.upload_media(req)
        if resp.ResponseMetadata.Error.Code:
            raise VodClientError(
                f"本地视频上传失败: [{resp.ResponseMetadata.Error.Code}] "
                f"{resp.ResponseMetadata.Error.Message}"
            )
        vid = resp.Result.Data.Vid
        if not vid:
            raise VodClientError("上传成功但未返回有效的 Vid")
        return vid

    def _upload_by_url(self, url: str) -> str:
        data = self._call_json(
            "UploadMediaByUrl",
            method="GET",
            params={
                "SpaceName": self.config.space_name,
                "URLSets": json.dumps([{"SourceUrl": url}]),
            },
        )
        jobs = data.get("Result", {}).get("Data", [])
        if not jobs or not jobs[0].get("JobId"):
            raise VodClientError(f"URL 拉取上传未返回 JobId: {data}")
        job_id = jobs[0]["JobId"]

        deadline = time.monotonic() + self.config.poll_timeout
        while time.monotonic() < deadline:
            status_data = self._call_json(
                "QueryUploadTaskInfo",
                method="GET",
                params={"JobIds": job_id},
            )
            media_infos = status_data.get("Result", {}).get("Data", {}).get("MediaInfoList", [])
            if media_infos:
                info = media_infos[0]
                state = info.get("State", "")
                if state == "success" and info.get("Vid"):
                    return info["Vid"]
                if state in {"failed", "error"}:
                    raise VodClientError(f"URL 上传失败: {info}")
            time.sleep(self.config.poll_interval)
        raise VodClientError(f"URL 上传超时 (JobId={job_id})")

    def start_cleaning_workflow(self, vid: str) -> str:
        """Trigger either the configured VOD workflow template or an on-demand StartExecution pipeline."""
        if self.config.workflow_template_id:
            data = self._call_json(
                "StartWorkflow",
                method="POST",
                body={
                    "Vid": vid,
                    "TemplateId": self.config.workflow_template_id,
                },
            )
            run_id = data.get("Result", {}).get("RunId")
            if not run_id:
                raise VodClientError(f"StartWorkflow 未返回 RunId: {data}")
            return run_id

        # On-demand unified VOD execution: auto subtitle erasure + vocal isolation (remove BGM & noise)
        execution_body = {
            "SpaceName": self.config.space_name,
            "Input": {
                "Type": "Vid",
                "Vid": vid,
            },
            "Operation": {
                "Type": "Task",
                "Task": {
                    "Type": "Erase",
                    "Erase": {
                        "Mode": "Auto",
                        "Auto": {
                            "Type": "Subtitle",
                        },
                        "WithAudio": True,
                        "AudioProcess": {
                            "VoiceSeparation": True,
                            "Denoise": True,
                            "KeepVocalOnly": True,
                        },
                    },
                },
            },
        }
        data = self._call_json("StartExecution", method="POST", body=execution_body)
        run_id = data.get("Result", {}).get("RunId")
        if not run_id:
            raise VodClientError(f"StartExecution 未返回 RunId: {data}")
        return run_id

    def wait_for_workflow(self, run_id: str) -> ExecutionResult:
        """Poll VOD workflow execution until it succeeds, fails, or times out."""
        deadline = time.monotonic() + self.config.poll_timeout
        while time.monotonic() < deadline:
            data = self._call_json(
                "GetWorkflowExecution",
                method="GET",
                params={"RunId": run_id},
            )
            result = data.get("Result", {})
            status = result.get("Status", "")
            if status in {"Success", "Finished", "Completed"}:
                download_url = self._extract_output_url(result)
                output_vid = result.get("OutputVid") or result.get("Vid")
                if not download_url and output_vid:
                    download_url = self.get_play_url(output_vid)
                return ExecutionResult(
                    run_id=run_id,
                    status=status,
                    output_vid=output_vid,
                    download_url=download_url,
                    raw_result=result,
                )
            if status in {"Failed", "Error", "Terminated", "Canceled"}:
                raise VodClientError(
                    f"VOD 工作流执行失败 (RunId={run_id}, Status={status}): {result}"
                )
            time.sleep(self.config.poll_interval)
        raise VodClientError(f"VOD 工作流轮询超时 (RunId={run_id})")

    def _extract_output_url(self, result: dict[str, Any]) -> str | None:
        for key in ("OutputUrl", "DownloadUrl", "MainPlayUrl"):
            if result.get(key):
                return str(result[key])
        outputs = result.get("Outputs") or result.get("TaskResults") or []
        for item in outputs:
            if isinstance(item, dict):
                for key in ("OutputUrl", "DownloadUrl", "Url", "MainPlayUrl"):
                    if item.get(key):
                        return str(item[key])
        return None

    def get_play_url(self, vid: str) -> str:
        """Resolve a downloadable playback URL for a processed Vid."""
        data = self._call_json(
            "GetPlayInfo",
            method="GET",
            params={"Vid": vid},
        )
        play_list = data.get("Result", {}).get("PlayInfoList", [])
        if not play_list or not play_list[0].get("MainPlayUrl"):
            raise VodClientError(f"无法获取成品视频下载地址 (Vid={vid}): {data}")
        return str(play_list[0]["MainPlayUrl"])

    def download_file(self, url: str, destination: Path) -> Path:
        """Stream-download the processed video to local disk."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        with urlopen(url, timeout=120) as resp, destination.open("wb") as fh:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
        return destination

    def delete_media(self, vid: str) -> None:
        """Delete temporary uploaded source media from VOD to save storage cost."""
        self._call_json(
            "DeleteMedia",
            method="GET",
            params={"Vids": vid},
        )
