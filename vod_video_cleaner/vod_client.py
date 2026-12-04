"""Volcengine VOD API client wrapper for subtitle erasure and vocal isolation."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence
from urllib.parse import urlparse
from urllib.request import urlopen

from .config import VodConfig

COMPILE_VIDEO_AUDIO_WORKFLOW_ID = "loki://167984726"

# Directly downloadable single-file video containers (excludes audio-only & HLS/DASH manifests)
DIRECT_DOWNLOAD_VIDEO_FORMATS: frozenset[str] = frozenset(
    {"mp4", "mov", "mkv", "flv", "ts", "webm", "avi", "m4v"}
)
PLAYLIST_EXTENSIONS: frozenset[str] = frozenset({".m3u8", ".mpd"})

# Newer VOD 2025-01-01 actions are not yet bundled in volcengine.vod.VodServiceConfig.get_api_info()
# (as of volcengine 1.0.231). Following Volcengine's official mcp_server_vod implementation, we
# register them onto VodService.api_info when initializing the service.
EXTRA_VOD_API_SPECS: dict[str, tuple[str, str, dict[str, str]]] = {
    "StartExecution": ("POST", "/", {"Action": "StartExecution", "Version": "2025-01-01"}),
    "GetExecution": ("GET", "/", {"Action": "GetExecution", "Version": "2025-01-01"}),
}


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
    output_file_id: str | None = None
    download_url: str | None = None
    erase_run_id: str | None = None
    voice_run_id: str | None = None
    mux_task_id: str | None = None
    intermediate_vids: list[str] = field(default_factory=list)
    intermediate_file_names: list[str] = field(default_factory=list)
    erase_areas: list[dict[str, Any]] = field(default_factory=list)
    raw_result: dict[str, Any] | None = None


def _is_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _format_vcreative_media_ref(media_obj: dict[str, Any]) -> str | None:
    """Format a VOD Execution artifact (`Vid` or `FileName`) for AsyncVCreativeTask.

    Official Volcengine VOD AudioExtract responses commonly return `FileName` (e.g. `"speech.aac"`)
    without `Vid`. AsyncVCreativeTask (`loki://167984726`) accepts both `vid://<Vid>` and
    `directurl://<FileName>`.
    """
    if not isinstance(media_obj, dict):
        return None
    vid = str(media_obj.get("Vid") or "").strip()
    if vid:
        return f"vid://{vid}"
    file_name = str(media_obj.get("FileName") or "").strip()
    if file_name:
        return f"directurl://{file_name}"
    return None


def _normalize_vcreative_ref(ref: str) -> str:
    if ref.startswith(("vid://", "directurl://", "http://", "https://")):
        return ref
    return f"vid://{ref}"


def _classify_workflow_status(status: Any) -> tuple[str, str]:
    """Classify GetWorkflowExecution / GetWorkflowExecutionResult Status values.

    Official Volcengine GetWorkflowExecution status contract:
      - `"0"`: succeeded
      - `"PendingStart"` / `"Running"`: in progress
      - `"1000"`..`"1999"`: user error failure
      - `"2000"`..`"2999"`: system error failure
      - `"Terminated"`: terminated by user
    """
    raw = "" if status is None else str(status).strip()
    if raw == "0":
        return "success", raw
    if raw in {"PendingStart", "Running", ""}:
        return "running", raw
    if raw in {"Terminated", "Failed", "Error", "Canceled"}:
        return "failed", raw
    if raw.isdigit():
        return "failed", raw
    if raw in {"Success", "Finished", "Completed"}:
        return "success", raw
    return "running", raw


def _is_direct_video_artifact(
    item: dict[str, Any],
    *,
    require_explicit_video_type: bool = False,
    allow_unspecified_format: bool = False,
    url: str | None = None,
) -> bool:
    """Return True iff `item` represents an unencrypted, directly downloadable single-file video."""
    if not isinstance(item, dict):
        return False
    if item.get("Encrypt") is True:
        return False

    file_type = str(item.get("FileType") or "").strip().lower()
    if require_explicit_video_type:
        if file_type != "video":
            return False
    elif file_type and file_type != "video":
        return False

    candidate_url = url or str(item.get("MainPlayUrl") or item.get("StoreUri") or "").strip()
    url_suffix = Path(urlparse(candidate_url).path).suffix.lower() if candidate_url else ""
    if url_suffix in PLAYLIST_EXTENSIONS:
        return False

    fmt = str(item.get("Format") or "").strip().lower()
    if fmt:
        return fmt in DIRECT_DOWNLOAD_VIDEO_FORMATS

    if url_suffix.startswith("."):
        return url_suffix[1:] in DIRECT_DOWNLOAD_VIDEO_FORMATS

    return allow_unspecified_format


class VolcengineVodClient:
    """Thin wrapper over volcengine.vod.VodService."""

    def __init__(self, config: VodConfig) -> None:
        self.config = config
        self._service: Any = None

    @staticmethod
    def register_extra_apis(service: Any) -> None:
        """Register VOD 2025-01-01 StartExecution/GetExecution actions on VodService.api_info."""
        from volcengine.ApiInfo import ApiInfo

        for action, (method, path, query) in EXTRA_VOD_API_SPECS.items():
            if action not in service.api_info:
                service.api_info[action] = ApiInfo(method, path, dict(query), {}, {})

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
        self.register_extra_apis(service)
        self._service = service
        return service

    def _call_api(
        self,
        action: str,
        *,
        method: str = "GET",
        params: dict[str, Any] | None = None,
        form: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        service = self._get_service()
        verb = method.upper()
        try:
            if verb == "GET":
                raw = service.get(action, params or {})
            elif verb == "FORM":
                raw = service.post(action, params or {}, form or {})
            elif verb == "JSON":
                raw = service.json(action, params or {}, json.dumps(body or {}))
            else:
                raise ValueError(f"Unsupported VOD call method: {method}")
        except VodClientError:
            raise
        except Exception as exc:
            detail = exc.args[0] if exc.args else exc
            if isinstance(detail, bytes):
                detail = detail.decode("utf-8", errors="replace")
            raise VodClientError(f"VOD API {action} 调用失败: {detail}") from exc

        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        data = json.loads(raw) if isinstance(raw, str) else raw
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
            self._call_api(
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
                f"将复用已配置的工作流模板 ID: `{self.config.workflow_template_id}`（GET StartWorkflow）。"
            )
        else:
            messages.append(
                "未配置 VOD_WORKFLOW_TEMPLATE_ID，实际执行时将通过 VOD 2025-01-01 StartExecution "
                "（Erase 自动去字幕 -> AudioExtract 人声分离）+ AsyncVCreativeTask 云端合流完成处理。"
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
        url_item: dict[str, str] = {"SourceUrl": url}
        suffix = Path(urlparse(url).path).suffix
        if suffix and len(suffix) <= 8:
            url_item["FileExtension"] = suffix

        # Official SDK VodService.upload_media_by_url sends form-encoded POST via self.post()
        data = self._call_api(
            "UploadMediaByUrl",
            method="FORM",
            form={
                "SpaceName": self.config.space_name,
                "URLSets": json.dumps([url_item]),
            },
        )
        jobs = data.get("Result", {}).get("Data", [])
        if not jobs or not jobs[0].get("JobId"):
            raise VodClientError(f"URL 拉取上传未返回 JobId: {data}")
        job_id = jobs[0]["JobId"]

        deadline = time.monotonic() + self.config.poll_timeout
        while time.monotonic() < deadline:
            status_data = self._call_api(
                "QueryUploadTaskInfo",
                method="GET",
                params={"JobIds": job_id},
            )
            media_infos = status_data.get("Result", {}).get("Data", {}).get("MediaInfoList", [])
            if media_infos:
                info = media_infos[0]
                state = info.get("State", "")
                if state == "success" and info.get("Vid"):
                    return str(info["Vid"])
                if state in {"failed", "error"}:
                    raise VodClientError(f"URL 上传失败: {info}")
            time.sleep(self.config.poll_interval)
        raise VodClientError(f"URL 上传超时 (JobId={job_id})")

    def start_template_workflow(self, vid: str) -> str:
        """Trigger a pre-configured VOD workflow template via GET StartWorkflow."""
        # Official SDK VodService.start_workflow sends GET query params via self.get()
        data = self._call_api(
            "StartWorkflow",
            method="GET",
            params={
                "Vid": vid,
                "TemplateId": self.config.workflow_template_id,
            },
        )
        run_id = data.get("Result", {}).get("RunId")
        if not run_id:
            raise VodClientError(f"StartWorkflow 未返回 RunId: {data}")
        return str(run_id)

    def wait_for_template_workflow(self, run_id: str, *, source_vid: str | None = None) -> ExecutionResult:
        """Poll GET GetWorkflowExecution for a template workflow and resolve a verified output artifact.

        Never falls back to downloading the original uploaded `source_vid`: if no processed
        artifact (`OutputUrl`, new `OutputVid`, or `TranscodeInfos[].FileId`) can be verified,
        raises `VodClientError`.
        """
        deadline = time.monotonic() + self.config.poll_timeout
        while time.monotonic() < deadline:
            data = self._call_api(
                "GetWorkflowExecution",
                method="GET",
                params={"RunId": run_id},
            )
            result = data.get("Result", {})
            state, raw_status = _classify_workflow_status(result.get("Status"))
            if state == "success":
                return self._resolve_template_workflow_output(
                    run_id=run_id,
                    status=raw_status,
                    exec_result=result,
                    source_vid=source_vid,
                )
            if state == "failed":
                raise VodClientError(
                    f"VOD 模板工作流执行失败 (RunId={run_id}, Status={raw_status}): {result}"
                )
            time.sleep(self.config.poll_interval)
        raise VodClientError(f"VOD 模板工作流轮询超时 (RunId={run_id})")

    def _resolve_template_workflow_output(
        self,
        *,
        run_id: str,
        status: str,
        exec_result: dict[str, Any],
        source_vid: str | None,
    ) -> ExecutionResult:
        detail_data = self._call_api(
            "GetWorkflowExecutionResult",
            method="GET",
            params={"RunId": run_id},
        )
        detail_result = detail_data.get("Result", {})
        detail_state, detail_status = _classify_workflow_status(detail_result.get("Status"))
        if detail_state == "failed":
            raise VodClientError(
                f"VOD 模板工作流结果失败 (RunId={run_id}, Status={detail_status}): {detail_result}"
            )

        # 1. Explicit direct output URL returned by workflow result
        download_url = (
            self._extract_output_url(detail_result)
            or self._extract_output_url(exec_result)
        )
        if download_url:
            out_vid = detail_result.get("OutputVid") or exec_result.get("OutputVid")
            return ExecutionResult(
                run_id=run_id,
                status=status,
                output_vid=str(out_vid) if out_vid else None,
                download_url=download_url,
                raw_result={"execution": exec_result, "result": detail_result},
            )

        # 2. Distinct OutputVid produced by workflow (must differ from original source_vid)
        output_vid = detail_result.get("OutputVid") or exec_result.get("OutputVid")
        output_vid_error: VodClientError | None = None
        if output_vid and str(output_vid) != str(source_vid or ""):
            try:
                play_url = self.get_play_url(str(output_vid), need_original=True)
                return ExecutionResult(
                    run_id=run_id,
                    status=status,
                    output_vid=str(output_vid),
                    download_url=play_url,
                    raw_result={"execution": exec_result, "result": detail_result},
                )
            except VodClientError as exc:
                output_vid_error = exc

        # 3. TranscodeInfos[].FileId filtered to direct single-file videos, matched against GetPlayInfo
        transcode_infos = detail_result.get("TranscodeInfos") or []
        file_ids = [
            str(item["FileId"]).strip()
            for item in transcode_infos
            if isinstance(item, dict)
            and str(item.get("FileId") or "").strip()
            and _is_direct_video_artifact(
                item, require_explicit_video_type=False, allow_unspecified_format=True
            )
        ]
        result_vid = str(
            detail_result.get("Vid") or exec_result.get("Vid") or source_vid or ""
        ).strip()
        if file_ids and result_vid:
            matched_file_id, matched_url = self.get_play_url_by_file_ids(result_vid, file_ids)
            return ExecutionResult(
                run_id=run_id,
                status=status,
                output_vid=result_vid,
                output_file_id=matched_file_id,
                download_url=matched_url,
                raw_result={"execution": exec_result, "result": detail_result},
            )

        if output_vid_error is not None:
            raise output_vid_error

        if transcode_infos and not file_ids:
            raise VodClientError(
                f"VOD 模板工作流已完成 (RunId={run_id}, Status={status})，但 TranscodeInfos 中"
                f"不包含可直接下载的单文件视频产物（仅支持未加密单文件视频如 mp4，不支持纯音频或 HLS/DASH 清单）。"
            )

        raise VodClientError(
            f"VOD 模板工作流已完成 (RunId={run_id}, Status={status})，但未在 "
            f"GetWorkflowExecutionResult 中找到可确认的处理产物（缺少可直下视频的 OutputUrl、"
            f"新 OutputVid 或 TranscodeInfos[].FileId）；为避免误将原片当作已处理成品，已中止下载。"
        )

    def start_subtitle_erasure(self, vid: str) -> str:
        """Submit a VOD 2025-01-01 StartExecution auto subtitle erasure task."""
        payload = {
            "Input": {"Type": "Vid", "Vid": vid},
            "Operation": {
                "Type": "Task",
                "Task": {
                    "Type": "Erase",
                    "Erase": {
                        "Mode": "Auto",
                        "NewVid": True,
                        "WithEraseInfo": True,
                        "Auto": {"Type": "Subtitle"},
                    },
                },
            },
        }
        data = self._call_api("StartExecution", method="JSON", body=payload)
        run_id = data.get("Result", {}).get("RunId")
        if not run_id:
            raise VodClientError(f"StartExecution (Erase) 未返回 RunId: {data}")
        return str(run_id)

    def start_voice_separation(self, vid: str) -> str:
        """Submit a VOD 2025-01-01 StartExecution voice/BGM separation task."""
        payload = {
            "Input": {"Type": "Vid", "Vid": vid},
            "Operation": {
                "Type": "Task",
                "Task": {
                    "Type": "AudioExtract",
                    "AudioExtract": {"Voice": True},
                },
            },
        }
        data = self._call_api("StartExecution", method="JSON", body=payload)
        run_id = data.get("Result", {}).get("RunId")
        if not run_id:
            raise VodClientError(f"StartExecution (AudioExtract) 未返回 RunId: {data}")
        return str(run_id)

    def wait_for_execution(self, run_id: str) -> dict[str, Any]:
        """Poll VOD 2025-01-01 GetExecution until the task reaches a terminal state."""
        deadline = time.monotonic() + self.config.poll_timeout
        while time.monotonic() < deadline:
            data = self._call_api(
                "GetExecution",
                method="GET",
                params={"RunId": run_id},
            )
            result = data.get("Result", {})
            status = result.get("Status", "")
            if status in {"Success", "Finished", "Completed"}:
                return result
            if status in {"Failed", "Error", "Terminated", "Canceled"}:
                raise VodClientError(
                    f"VOD StartExecution 任务失败 (RunId={run_id}, Status={status}, "
                    f"Code={result.get('Code', '')}): {result}"
                )
            time.sleep(self.config.poll_interval)
        raise VodClientError(f"VOD GetExecution 轮询超时 (RunId={run_id})")

    def start_video_audio_mux(self, video_ref: str, audio_ref: str) -> str:
        """Replace the erased video's audio with the isolated vocal track in VOD cloud.

        Both `video_ref` and `audio_ref` accept `vid://<Vid>`, `directurl://<FileName>`,
        or a bare Vid (normalized to `vid://<Vid>`).
        """
        payload = {
            "Uploader": self.config.space_name,
            "WorkflowId": COMPILE_VIDEO_AUDIO_WORKFLOW_ID,
            "ParamObj": {
                "space_name": self.config.space_name,
                "video": _normalize_vcreative_ref(video_ref),
                "audio": _normalize_vcreative_ref(audio_ref),
                "is_audio_reserve": False,
                "is_video_audio_sync": False,
            },
        }
        data = self._call_api("AsyncVCreativeTask", method="JSON", body=payload)
        result = data.get("Result", {})
        base_resp = result.get("BaseResp", {})
        status_code = base_resp.get("StatusCode", 0)
        if status_code not in (0, None):
            raise VodClientError(
                f"AsyncVCreativeTask 音视频合流提交失败: [{status_code}] "
                f"{base_resp.get('StatusMessage', '')}"
            )
        v_creative_id = result.get("VCreativeId")
        if not v_creative_id:
            raise VodClientError(f"AsyncVCreativeTask 未返回 VCreativeId: {data}")
        return str(v_creative_id)

    def wait_for_v_creative_task(self, v_creative_id: str) -> str:
        """Poll GET GetVCreativeTaskResult and return the merged output Vid."""
        deadline = time.monotonic() + self.config.poll_timeout
        while time.monotonic() < deadline:
            data = self._call_api(
                "GetVCreativeTaskResult",
                method="GET",
                params={"VCreativeId": v_creative_id},
            )
            result = data.get("Result", {})
            status = str(result.get("Status", "")).lower()
            if status == "success":
                output_json = result.get("OutputJson", {})
                if isinstance(output_json, str):
                    output_json = json.loads(output_json) if output_json.strip() else {}
                out_vid = output_json.get("vid") if isinstance(output_json, dict) else None
                if not out_vid:
                    raise VodClientError(
                        f"GetVCreativeTaskResult 完成但未返回成品 vid (VCreativeId={v_creative_id}): {result}"
                    )
                return str(out_vid)
            if status in {"failed", "error", "failed_run", "canceled"}:
                raise VodClientError(
                    f"云端音视频合流任务失败 (VCreativeId={v_creative_id}, Status={status}): {result}"
                )
            time.sleep(self.config.poll_interval)
        raise VodClientError(f"云端音视频合流轮询超时 (VCreativeId={v_creative_id})")

    def run_cleaning_pipeline(
        self,
        vid: str,
        *,
        on_intermediate_vid: Callable[[str], None] | None = None,
        on_intermediate_file_name: Callable[[str], None] | None = None,
    ) -> ExecutionResult:
        """Execute subtitle erasure + vocal isolation via template or default VOD 2025-01-01 pipeline."""
        if self.config.workflow_template_id:
            run_id = self.start_template_workflow(vid)
            return self.wait_for_template_workflow(run_id, source_vid=vid)

        intermediate_vids: list[str] = []
        intermediate_file_names: list[str] = []

        def _record_artifact(media_obj: Any) -> None:
            if not isinstance(media_obj, dict):
                return
            art_vid = str(media_obj.get("Vid") or "").strip()
            art_file = str(media_obj.get("FileName") or "").strip()
            if art_vid and art_vid != vid and art_vid not in intermediate_vids:
                intermediate_vids.append(art_vid)
                if on_intermediate_vid is not None:
                    on_intermediate_vid(art_vid)
            elif not art_vid and art_file and art_file not in intermediate_file_names:
                intermediate_file_names.append(art_file)
                if on_intermediate_file_name is not None:
                    on_intermediate_file_name(art_file)

        # Step 1: Run subtitle erasure first; only submit voice separation after erasure succeeds
        # so an early erasure failure never leaves an untracked AudioExtract job running in cloud.
        erase_run_id = self.start_subtitle_erasure(vid)
        erase_result = self.wait_for_execution(erase_run_id)
        erase_task = erase_result.get("Output", {}).get("Task", {}).get("Erase", {})
        erase_file = erase_task.get("File") or {}
        erased_video_ref = _format_vcreative_media_ref(erase_file)
        if not erased_video_ref:
            raise VodClientError(
                f"字幕擦除完成但未返回有效产物 Vid 或 FileName (RunId={erase_run_id}): {erase_result}"
            )
        _record_artifact(erase_file)
        erase_areas = erase_task.get("Info", {}).get("Areas") or []

        # Step 2: Run voice separation; official VOD responses may return FileName without Vid.
        voice_run_id = self.start_voice_separation(vid)
        voice_result = self.wait_for_execution(voice_run_id)
        audio_extract = voice_result.get("Output", {}).get("Task", {}).get("AudioExtract", {})
        voice_obj = audio_extract.get("Voice") or {}
        background_obj = audio_extract.get("Background") or {}
        _record_artifact(background_obj)
        voice_audio_ref = _format_vcreative_media_ref(voice_obj)
        if not voice_audio_ref:
            raise VodClientError(
                f"人声分离完成但未返回有效人声 Vid 或 FileName (RunId={voice_run_id}): {voice_result}"
            )
        _record_artifact(voice_obj)

        # Step 3: Mux subtitle-erased video + isolated pure vocal track in VOD cloud.
        mux_task_id = self.start_video_audio_mux(erased_video_ref, voice_audio_ref)
        final_vid = self.wait_for_v_creative_task(mux_task_id)
        download_url = self.get_play_url(final_vid, need_original=True)

        return ExecutionResult(
            run_id=f"{erase_run_id}+{voice_run_id}+{mux_task_id}",
            status="Success",
            output_vid=final_vid,
            download_url=download_url,
            erase_run_id=erase_run_id,
            voice_run_id=voice_run_id,
            mux_task_id=mux_task_id,
            intermediate_vids=intermediate_vids,
            intermediate_file_names=intermediate_file_names,
            erase_areas=erase_areas if isinstance(erase_areas, list) else [],
            raw_result={
                "erase": erase_result,
                "voice_separation": voice_result,
                "mux_task_id": mux_task_id,
                "final_vid": final_vid,
            },
        )

    def _extract_output_url(self, result: dict[str, Any]) -> str | None:
        if not isinstance(result, dict):
            return None
        for key in ("OutputUrl", "DownloadUrl", "MainPlayUrl"):
            candidate = str(result.get(key) or "").strip()
            if candidate and _is_direct_video_artifact(
                result,
                require_explicit_video_type=False,
                allow_unspecified_format=False,
                url=candidate,
            ):
                return candidate
        outputs = result.get("Outputs") or result.get("TaskResults") or []
        for item in outputs:
            if not isinstance(item, dict):
                continue
            for key in ("OutputUrl", "DownloadUrl", "Url", "MainPlayUrl"):
                candidate = str(item.get(key) or "").strip()
                if candidate and _is_direct_video_artifact(
                    item,
                    require_explicit_video_type=False,
                    allow_unspecified_format=False,
                    url=candidate,
                ):
                    return candidate
        return None

    def get_play_url(self, vid: str, *, need_original: bool = True) -> str:
        """Resolve a directly downloadable single-file video playback URL for a Vid."""
        data = self._call_api(
            "GetPlayInfo",
            method="GET",
            params={
                "Vid": vid,
                "Ssl": "1",
                "FileType": "video",
                "NeedOriginal": "1" if need_original else "0",
            },
        )
        play_list = data.get("Result", {}).get("PlayInfoList", [])
        for item in play_list:
            if not isinstance(item, dict):
                continue
            play_url = str(item.get("MainPlayUrl") or "").strip()
            if play_url and _is_direct_video_artifact(
                item,
                require_explicit_video_type=False,
                allow_unspecified_format=False,
                url=play_url,
            ):
                return play_url
        raise VodClientError(
            f"无法获取可直接下载的单文件视频地址 (Vid={vid}，已跳过纯音频或 HLS/DASH 清单): {data}"
        )

    def get_play_url_by_file_ids(self, vid: str, expected_file_ids: Sequence[str]) -> tuple[str, str]:
        """Resolve a directly downloadable single-file video URL matching `expected_file_ids`.

        Rejects audio-only streams, encrypted streams, and playlist formats (HLS/DASH).
        """
        expected_set = {str(fid).strip() for fid in expected_file_ids if str(fid).strip()}
        data = self._call_api(
            "GetPlayInfo",
            method="GET",
            params={
                "Vid": vid,
                "Ssl": "1",
                "FileType": "video",
                "NeedOriginal": "0",
                "GetAll": "true",
            },
        )
        play_list = data.get("Result", {}).get("PlayInfoList", [])
        for item in play_list:
            if not isinstance(item, dict):
                continue
            file_id = str(item.get("FileId") or "").strip()
            play_url = str(item.get("MainPlayUrl") or "").strip()
            if (
                file_id in expected_set
                and play_url
                and _is_direct_video_artifact(
                    item, require_explicit_video_type=True, url=play_url
                )
            ):
                return file_id, play_url
        raise VodClientError(
            f"在 GetPlayInfo 结果中未找到与工作流产物 FileId ({sorted(expected_set)}) 匹配的"
            f"可直接下载单文件视频地址 (Vid={vid}，要求 FileType=video 且封装格式为单文件视频如 mp4，"
            f"不支持纯音频或 HLS/DASH 清单)；已中止下载。"
        )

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

    def delete_media(self, vids: str | Sequence[str]) -> None:
        """Delete temporary uploaded/intermediate media by Vid via GET DeleteMedia."""
        if isinstance(vids, str):
            vid_list = [vids] if vids else []
        else:
            vid_list = [v for v in vids if v]
        unique_vids = list(dict.fromkeys(vid_list))
        if not unique_vids:
            return
        self._call_api(
            "DeleteMedia",
            method="GET",
            params={"Vids": ",".join(unique_vids)},
        )

    def delete_media_tos_files(self, file_names: Sequence[str]) -> tuple[list[str], list[str]]:
        """Delete FileName-only intermediate TOS artifacts via form POST DeleteMediaTosFile.

        Returns `(deleted_file_names, failed_file_names)` parsed from `Result.FailedFileNames`.
        """
        unique_files = list(dict.fromkeys(f for f in file_names if f))
        if not unique_files:
            return [], []
        data = self._call_api(
            "DeleteMediaTosFile",
            method="FORM",
            form={
                "SpaceName": self.config.space_name,
                "FileNames": json.dumps(unique_files),
            },
        )
        raw_failed = data.get("Result", {}).get("FailedFileNames") or []
        failed_files = [str(f) for f in raw_failed if str(f)]
        failed_set = set(failed_files)
        deleted_files = [f for f in unique_files if f not in failed_set]
        return deleted_files, failed_files
