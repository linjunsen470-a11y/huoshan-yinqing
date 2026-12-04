# Volcengine VOD 视频字幕智能擦除 + 人声分离 CLI

基于火山引擎视频点播（VOD）云端能力，无需本地 GPU，一条命令完成：
1. 上传本地视频（`upload_media`）或拉取公网视频 URL（form POST `UploadMediaByUrl`）到 VOD 空间
2. 执行视频字幕擦除与纯人声保留：
   - **已配置 `VOD_WORKFLOW_TEMPLATE_ID`**：调用 `GET StartWorkflow` 触发你的自定义 VOD 工作流模板，轮询 `GetWorkflowExecution` / `GetWorkflowExecutionResult`
   - **未配置模板（默认云端管线）**：自动注册 VOD `2025-01-01` `StartExecution` / `GetExecution` 接口并按官方协议执行三步云端处理：
     1. `StartExecution` (`Erase`, `Mode=Auto`, `Auto.Type=Subtitle`, `NewVid=true`, `WithEraseInfo=true`) 自动检测字幕框并无损擦除
     2. `StartExecution` (`AudioExtract`, `Voice=true`) AI 分离人声与背景音乐/杂音
     3. `AsyncVCreativeTask` (`WorkflowId=loki://167984726`, `is_audio_reserve=false`) 云端将去字幕视频与纯人声音轨合成成品视频
3. 轮询任务进度并通过 `GetPlayInfo` 下载成品视频到本地（批量处理保留相对子目录并对同名冲突自动去重，绝不覆盖）
4. 无论成功还是中途失败，默认在 `finally` 中自动清理 VOD 云端临时上传的原视频与中间产物（传 `--keep-remote` 可保留）

## 安装依赖

```bash
pip install -r requirements.txt
```

## 环境变量配置

复制 `.env.example` 为 `.env` 并填写你的火山引擎凭证与 VOD 空间信息：

```bash
cp .env.example .env
```

必填项：
- `VOLC_ACCESSKEY`：火山引擎 AccessKey ID
- `VOLC_SECRETKEY`：火山引擎 SecretKey
- `VOD_SPACE_NAME`：火山引擎视频点播空间名称

可选项：
- `VOD_REGION`：区域（默认 `cn-north-1`）
- `VOD_WORKFLOW_TEMPLATE_ID`：已在 VOD 控制台配置好的工作流模板 ID；留空时使用上述默认三步云端管线。

## 使用方法

### 1. 环境预检（`--dry-run`，不上传不扣费）

```bash
python3 -m vod_video_cleaner --dry-run
```

### 2. 处理单个本地视频或 URL

```bash
python3 -m vod_video_cleaner ./demo.mp4 -o ./output --report ./output/report.json
python3 -m vod_video_cleaner https://example.com/demo.mp4 -o ./output
```

### 3. 批量处理整个目录（保留子目录结构，防止同名覆盖）

```bash
python3 -m vod_video_cleaner ./videos_dir -o ./output --report ./output/batch_report.json
```

### 4. 保留云端临时原视频

```bash
python3 -m vod_video_cleaner ./demo.mp4 -o ./output --keep-remote
```
