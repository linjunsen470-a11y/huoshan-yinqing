"""Configuration loading and validation for Volcengine VOD cleaner."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def load_dotenv(dotenv_path: Path | None = None) -> None:
    """Load simple KEY=VALUE pairs from a .env file without overriding existing env vars."""
    path = dotenv_path or Path.cwd() / ".env"
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass(frozen=True)
class VodConfig:
    access_key: str
    secret_key: str
    space_name: str
    region: str = "cn-north-1"
    workflow_template_id: str = ""
    poll_interval: int = 5
    poll_timeout: int = 1800

    @classmethod
    def from_env(
        cls,
        *,
        template_id_override: str | None = None,
        dotenv_path: Path | None = None,
    ) -> "VodConfig":
        load_dotenv(dotenv_path)
        access_key = (
            os.getenv("VOLC_ACCESSKEY")
            or os.getenv("VOLCENGINE_ACCESS_KEY")
            or ""
        ).strip()
        secret_key = (
            os.getenv("VOLC_SECRETKEY")
            or os.getenv("VOLCENGINE_SECRET_KEY")
            or ""
        ).strip()
        space_name = os.getenv("VOD_SPACE_NAME", "").strip()
        region = os.getenv("VOD_REGION", "cn-north-1").strip() or "cn-north-1"
        template_id = (
            template_id_override
            if template_id_override is not None
            else os.getenv("VOD_WORKFLOW_TEMPLATE_ID", "")
        ).strip()
        poll_interval = int(os.getenv("VOD_POLL_INTERVAL", "5"))
        poll_timeout = int(os.getenv("VOD_POLL_TIMEOUT", "1800"))

        return cls(
            access_key=access_key,
            secret_key=secret_key,
            space_name=space_name,
            region=region,
            workflow_template_id=template_id,
            poll_interval=max(1, poll_interval),
            poll_timeout=max(10, poll_timeout),
        )

    def validate(self) -> list[str]:
        errors: list[str] = []
        if not self.access_key:
            errors.append("缺少环境变量 VOLC_ACCESSKEY（或 VOLCENGINE_ACCESS_KEY）")
        if not self.secret_key:
            errors.append("缺少环境变量 VOLC_SECRETKEY（或 VOLCENGINE_SECRET_KEY）")
        if not self.space_name:
            errors.append("缺少环境变量 VOD_SPACE_NAME（火山引擎 VOD 空间名称）")
        return errors
