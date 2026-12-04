# Volcengine VOD 视频字幕智能擦除 + 人声分离 CLI

基于火山引擎视频点播（VOD）云端工作流，无需本地 GPU，一条命令完成：
1. 上传本地视频或拉取公网视频 URL 到 VOD 空间
2. 触发 VOD 统一工作流：**视频自动检测并智能擦除字幕 + 音频人声分离（去除背景音乐与杂音）**
3. 轮询任务进度并自动下载成品视频到本地
4. 默认自动清理 VOD 云端临时上传的原视频（节省存储费用），并输出处理报告（支持 JSON 导出）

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
- `VOD_WORKFLOW_TEMPLATE_ID`：已在 VOD 控制台配置好的「去字幕 + 人声分离」工作流模板 ID；留空时将通过 `StartExecution` 自动编排。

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

### 3. 批量处理整个目录

```bash
python3 -m vod_video_cleaner ./videos_dir -o ./output --report ./output/batch_report.json
```

### 4. 保留云端临时原视频

```bash
python3 -m vod_video_cleaner ./demo.mp4 -o ./output --keep-remote
```
