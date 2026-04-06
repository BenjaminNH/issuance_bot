from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=None,
        env_prefix="ISSUANCE_BOT_",
        extra="ignore",
    )

    app_env: str = "development"
    app_data_dir: Path = Path("var")
    sqlite_path: Path | None = None
    log_level: str = "INFO"

    wechat_window_title: str = "微信"
    wechat_poll_seconds: int = 10
    wechat_monitored_sessions: str | None = None
    wechat_download_dir: Path | None = None
    wechat_screenshot_dir: Path | None = None

    gmail_mailbox_address: str | None = None
    gmail_client_secret_path: Path | None = None
    gmail_token_path: Path | None = None
    gmail_poll_seconds: int = 45
    gmail_search_query: str = "in:anywhere newer_than:7d"
    gmail_sync_state_path: Path | None = None

    ocr_provider: str = "tencent_ocr"
    ocr_concurrency: int = 2
    ocr_raw_result_dir: Path | None = None
    tencent_secret_id: str | None = None
    tencent_secret_key: str | None = None
    tencent_ocr_region: str = "ap-guangzhou"
    tencent_ocr_endpoint: str = "ocr.tencentcloudapi.com"
    baidu_api_key: str | None = None
    baidu_secret_key: str | None = None
    vision_fallback_provider: str = "disabled"
    vision_fallback_model: str | None = None
    llm_provider: str = "disabled"
    llm_model: str | None = None
    openrouter_api_key: str | None = None
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_extra_headers: dict[str, str] | None = None
    insurance_product_line: str = "motorcycle"
    default_accident_insurance_amount: int = 200

    bpic_browser_profile_dir: Path | None = None
    bpic_storage_state_path: Path | None = None
    bpic_accident_products_path: Path | None = None
    bpic_base_url: str | None = None
    bpic_bootstrap_url: str | None = None
    bpic_username: str | None = None
    bpic_password: str | None = None
    bpic_motorcycle_agent_name: str | None = None
    bpic_motorcycle_handler_name: str | None = None

    sqlite_echo: bool = Field(default=False, exclude=True)

    @property
    def resolved_app_data_dir(self) -> Path:
        return self.app_data_dir.resolve()

    @property
    def resolved_sqlite_path(self) -> Path:
        if self.sqlite_path is not None:
            return self.sqlite_path.resolve()
        return (self.resolved_app_data_dir / "db" / "issuance_bot.db").resolve()

    @property
    def resolved_wechat_download_dir(self) -> Path:
        return (self.wechat_download_dir or (self.resolved_app_data_dir / "channel" / "downloads")).resolve()

    @property
    def resolved_wechat_screenshot_dir(self) -> Path:
        return (self.wechat_screenshot_dir or (self.resolved_app_data_dir / "channel" / "screenshots")).resolve()

    @property
    def resolved_wechat_monitored_sessions(self) -> list[str]:
        value = self.wechat_monitored_sessions
        if not value:
            return []
        resolved: list[str] = []
        seen: set[str] = set()
        for item in str(value).split(","):
            session_name = item.strip()
            if not session_name or session_name in seen:
                continue
            seen.add(session_name)
            resolved.append(session_name)
        return resolved

    @property
    def resolved_mail_dir(self) -> Path:
        return (self.resolved_app_data_dir / "mail").resolve()

    @property
    def resolved_ocr_result_dir(self) -> Path:
        return (self.ocr_raw_result_dir or (self.resolved_app_data_dir / "channel" / "ocr")).resolve()

    @property
    def resolved_gmail_sync_state_path(self) -> Path:
        return (self.gmail_sync_state_path or (self.resolved_mail_dir / "gmail-sync-state.json")).resolve()

    @property
    def resolved_browser_dir(self) -> Path:
        return (self.resolved_app_data_dir / "browser").resolve()

    @property
    def resolved_diagnostics_dir(self) -> Path:
        return (self.resolved_app_data_dir / "diagnostics").resolve()

    @property
    def resolved_cases_dir(self) -> Path:
        return (self.resolved_app_data_dir / "cases").resolve()

    @property
    def resolved_bpic_browser_profile_dir(self) -> Path:
        return (self.bpic_browser_profile_dir or (self.resolved_browser_dir / "bpic_motor_profile")).resolve()

    @property
    def resolved_bpic_storage_state_path(self) -> Path:
        return (self.bpic_storage_state_path or (self.resolved_browser_dir / "bpic_storage_state.json")).resolve()

    @property
    def resolved_bpic_accident_products_path(self) -> Path:
        if self.bpic_accident_products_path is not None:
            return self.bpic_accident_products_path.resolve()
        local_path = (Path("config") / "bpic_motor_accident_products.local.json").resolve()
        if local_path.exists():
            return local_path
        return (Path("config") / "bpic_motor_accident_products.example.json").resolve()

    @property
    def resolved_bpic_diagnostics_dir(self) -> Path:
        return (self.resolved_diagnostics_dir / "bpic_motor").resolve()

    def runtime_directories(self) -> list[Path]:
        return [
            self.resolved_sqlite_path.parent,
            self.resolved_wechat_download_dir,
            self.resolved_wechat_screenshot_dir,
            self.resolved_mail_dir,
            self.resolved_ocr_result_dir,
            self.resolved_browser_dir,
            self.resolved_diagnostics_dir,
            self.resolved_cases_dir,
        ]

    def ensure_runtime_directories(self) -> None:
        for path in self.runtime_directories():
            path.mkdir(parents=True, exist_ok=True)

    def summary(self) -> dict[str, object]:
        return {
            "app_env": self.app_env,
            "app_data_dir": str(self.resolved_app_data_dir),
            "sqlite_path": str(self.resolved_sqlite_path),
            "log_level": self.log_level,
            "wechat_window_title": self.wechat_window_title,
            "wechat_poll_seconds": self.wechat_poll_seconds,
            "wechat_monitored_sessions": self.resolved_wechat_monitored_sessions,
            "wechat_download_dir": str(self.resolved_wechat_download_dir),
            "wechat_screenshot_dir": str(self.resolved_wechat_screenshot_dir),
            "gmail_mailbox_address": self.gmail_mailbox_address,
            "gmail_client_secret_path": str(self.gmail_client_secret_path) if self.gmail_client_secret_path else None,
            "gmail_token_path": str(self.gmail_token_path) if self.gmail_token_path else None,
            "gmail_poll_seconds": self.gmail_poll_seconds,
            "gmail_search_query": self.gmail_search_query,
            "gmail_sync_state_path": str(self.resolved_gmail_sync_state_path),
            "ocr_provider": self.ocr_provider,
            "ocr_concurrency": self.ocr_concurrency,
            "ocr_raw_result_dir": str(self.resolved_ocr_result_dir),
            "tencent_secret_id_configured": bool(self.tencent_secret_id),
            "tencent_ocr_region": self.tencent_ocr_region,
            "tencent_ocr_endpoint": self.tencent_ocr_endpoint,
            "baidu_api_key_configured": bool(self.baidu_api_key),
            "baidu_secret_key_configured": bool(self.baidu_secret_key),
            "vision_fallback_provider": self.vision_fallback_provider,
            "llm_provider": self.llm_provider,
            "llm_model": self.llm_model,
            "openrouter_base_url": self.openrouter_base_url,
            "openrouter_api_key_configured": bool(self.openrouter_api_key),
            "insurance_product_line": self.insurance_product_line,
            "default_accident_insurance_amount": self.default_accident_insurance_amount,
            "bpic_browser_profile_dir": str(self.resolved_bpic_browser_profile_dir),
            "bpic_storage_state_path": str(self.resolved_bpic_storage_state_path),
            "bpic_accident_products_path": str(self.resolved_bpic_accident_products_path),
            "bpic_base_url": self.bpic_base_url,
            "bpic_bootstrap_url": self.bpic_bootstrap_url,
            "bpic_username_configured": bool(self.bpic_username),
            "bpic_motorcycle_agent_name": self.bpic_motorcycle_agent_name,
            "bpic_motorcycle_handler_name": self.bpic_motorcycle_handler_name,
        }


def load_settings(*, env_file: Path | None = None) -> AppSettings:
    if env_file is not None:
        return AppSettings(_env_file=env_file)

    default_env_file = Path(".env").resolve()
    if default_env_file.exists():
        return AppSettings(_env_file=default_env_file)

    return AppSettings()
