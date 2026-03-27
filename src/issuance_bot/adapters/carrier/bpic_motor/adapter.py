from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, Playwright, sync_playwright

from issuance_bot.adapters.carrier import (
    LoginBootstrapResult,
    PaymentArtifact,
    PreparationResult,
    SessionHealth,
    UnderwritingResult,
)
from issuance_bot.domain.enums import CaseStatus
from issuance_bot.infra.db.models import IssuanceCase
from issuance_bot.infra.settings import AppSettings


BPIC_REQUIRED_CASE_FIELDS = (
    "id_card",
    "vehicle_license",
)
HK_TZ = timezone(timedelta(hours=8))
AUTH_ARTIFACT_TOKENS = ("auth", "token", "session", "login", "ticket", "sso", "jwt", "sid", "user")


def _page_text_sample(page: Page, *, limit: int = 4000) -> str:
    try:
        body = page.locator("body").inner_text()
    except PlaywrightError:
        return ""
    cleaned = body.strip()
    return cleaned[:limit]


def _login_page_state(page: Page) -> str:
    try:
        if page.locator("#loginQRCode").count() > 0 and page.locator("#loginQRCode").first.is_visible():
            return "awaiting_scan"
    except PlaywrightError:
        pass
    try:
        if page.locator("input[placeholder='账号']").count() > 0:
            return "login_form"
    except PlaywrightError:
        pass
    return "transitioned"


def _classify_page_state(
    *,
    title: str,
    final_url: str,
    body_text_sample: str,
    has_login_prompt: bool,
    has_qr_prompt: bool,
) -> str:
    text = body_text_sample.strip()
    if "努力加载中" in text:
        return "shell_loading"
    if has_qr_prompt or "请使用微信扫码登录" in text:
        return "awaiting_scan"
    if has_login_prompt or all(token in text for token in ("账号", "密码", "登录")):
        return "login_required"
    if any(token in text for token in ("计算保费", "提交核保", "车辆", "客户", "险种")):
        return "workbench_ready"
    if "极速出单系统" in title or "bpic.com.cn" in final_url:
        return "shell_reached"
    return "unknown"


def _proposalnew_url(start_url: str) -> str:
    if "#/" not in start_url:
        return start_url.rstrip("/") + "/#/proposal/proposalnew/"
    prefix = start_url.split("#/", 1)[0]
    return f"{prefix}#/proposal/proposalnew/"


def _iso_expiry_from_qr_title(title: str | None) -> str | None:
    if not title:
        return None
    query = urlparse(title).query
    lifespan_values = parse_qs(query).get("lifespan", [])
    if not lifespan_values:
        return None
    lifespan = lifespan_values[0]
    try:
        parsed = datetime.strptime(lifespan, "%Y-%m-%d %H:%M:%S").replace(tzinfo=HK_TZ)
    except ValueError:
        return None
    return parsed.isoformat()


def _decode_data_url(data_url: str) -> bytes:
    prefix = "base64,"
    if prefix not in data_url:
        raise ValueError("Unsupported QR data URL format.")
    return base64.b64decode(data_url.split(prefix, 1)[1])


def _path_text(path: Path | None) -> str | None:
    return str(path) if path is not None else None


def _share_expiry_label(qr_expires_at: str | None) -> str:
    if not qr_expires_at:
        return "-- --"
    try:
        parsed = datetime.fromisoformat(qr_expires_at)
    except ValueError:
        return str(qr_expires_at)
    return parsed.strftime("%m-%d %H:%M")


def _load_share_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        Path(r"C:\Windows\Fonts\msyh.ttc"),
        Path(r"C:\Windows\Fonts\msyhbd.ttc"),
        Path(r"C:\Windows\Fonts\simhei.ttf"),
        Path(r"C:\Windows\Fonts\arial.ttf"),
    ]
    for candidate in candidates:
        if candidate.exists():
            try:
                return ImageFont.truetype(str(candidate), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _build_qr_share_image(
    *,
    qr_image_path: Path,
    share_image_path: Path,
    qr_expires_at: str | None,
) -> None:
    qr_image = Image.open(qr_image_path).convert("RGB")
    caption = f"过期时间 { _share_expiry_label(qr_expires_at) }"
    font = _load_share_font(size=20)
    padding_x = 20
    padding_top = 20
    padding_bottom = 24
    gap = 16

    probe = Image.new("RGB", (10, 10), "white")
    draw = ImageDraw.Draw(probe)
    text_bbox = draw.textbbox((0, 0), caption, font=font)
    text_width = text_bbox[2] - text_bbox[0]
    text_height = text_bbox[3] - text_bbox[1]

    canvas_width = max(qr_image.width + padding_x * 2, text_width + padding_x * 2)
    canvas_height = padding_top + qr_image.height + gap + text_height + padding_bottom
    canvas = Image.new("RGB", (canvas_width, canvas_height), "white")
    canvas_draw = ImageDraw.Draw(canvas)

    qr_left = (canvas_width - qr_image.width) // 2
    canvas.paste(qr_image, (qr_left, padding_top))

    text_left = (canvas_width - text_width) // 2
    text_top = padding_top + qr_image.height + gap
    canvas_draw.text((text_left, text_top), caption, fill="black", font=font)

    share_image_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(share_image_path)


def _looks_auth_related(name: str) -> bool:
    normalized = name.lower()
    return any(token in normalized for token in AUTH_ARTIFACT_TOKENS)


def _analyze_storage_state_dependencies(
    storage_state: dict[str, Any],
    *,
    validation_route: str,
    replay_check: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cookies = storage_state.get("cookies", []) if isinstance(storage_state, dict) else []
    origins = storage_state.get("origins", []) if isinstance(storage_state, dict) else []

    cookie_names = sorted(
        item["name"]
        for item in cookies
        if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]
    )
    session_cookie_names = sorted(
        item["name"]
        for item in cookies
        if isinstance(item, dict)
        and isinstance(item.get("name"), str)
        and item["name"]
        and item.get("expires") in {-1, None}
    )
    auth_candidate_names = sorted(name for name in cookie_names if _looks_auth_related(name))

    local_storage_keys_by_origin: dict[str, list[str]] = {}
    auth_candidate_keys: dict[str, list[str]] = {}
    for origin_item in origins:
        if not isinstance(origin_item, dict):
            continue
        origin = origin_item.get("origin")
        local_storage_items = origin_item.get("localStorage", [])
        if not isinstance(origin, str) or not origin:
            continue
        keys = sorted(
            entry["name"]
            for entry in local_storage_items
            if isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry["name"]
        )
        local_storage_keys_by_origin[origin] = keys
        auth_keys = [key for key in keys if _looks_auth_related(key)]
        if auth_keys:
            auth_candidate_keys[origin] = auth_keys

    return {
        "cookies": {
            "all_names": cookie_names,
            "session_cookie_names": session_cookie_names,
            "auth_candidate_names": auth_candidate_names,
        },
        "origins": {
            "local_storage_keys": local_storage_keys_by_origin,
            "auth_candidate_keys": auth_candidate_keys,
        },
        "recommended_persistence": {
            "must_save": [
                "storage_state.cookies",
                "storage_state.origins.localStorage",
                "browser_profile_dir",
            ],
            "validation_route": validation_route,
            "preferred_reuse_mode": (
                "storage_state_only"
                if replay_check and replay_check.get("proposal_page_state") == "workbench_ready"
                else "profile_plus_storage_state"
            ),
        },
    }


@dataclass(slots=True)
class BpicMotorAdapter:
    browser_profile_dir: Path | None = None
    storage_state_path: Path | None = None
    diagnostics_dir: Path | None = None
    base_url: str | None = None
    bootstrap_url: str | None = None
    username: str | None = None
    password: str | None = None

    carrier_code: str = "bpic_motor"

    @classmethod
    def from_settings(cls, settings: AppSettings) -> "BpicMotorAdapter":
        return cls(
            browser_profile_dir=settings.resolved_bpic_browser_profile_dir,
            storage_state_path=settings.resolved_bpic_storage_state_path,
            diagnostics_dir=settings.resolved_bpic_diagnostics_dir,
            base_url=getattr(settings, "bpic_base_url", None) or "https://biz.bpic.com.cn/motor/pspcc/app/#/",
            bootstrap_url=getattr(settings, "bpic_bootstrap_url", None) or "http://eservice.ciitc.com.cn/ePolicy/download",
            username=getattr(settings, "bpic_username", None),
            password=getattr(settings, "bpic_password", None),
        )

    def configuration_requirements(self) -> list[str]:
        missing: list[str] = []
        if self.browser_profile_dir is None:
            missing.append("bpic_browser_profile_dir")
        if self.storage_state_path is None:
            missing.append("bpic_storage_state_path")
        if not self.base_url:
            missing.append("bpic_base_url")
        if not self.bootstrap_url:
            missing.append("bpic_bootstrap_url")
        return missing

    def check_session(self) -> SessionHealth:
        missing_requirements = self.configuration_requirements()
        if missing_requirements:
            return SessionHealth(
                status="not_configured",
                is_authenticated=False,
                summary="BPIC motor adapter configuration is incomplete.",
                missing_requirements=missing_requirements,
            )

        diagnostics = {
            "browser_profile_dir": str(self.browser_profile_dir),
            "storage_state_path": str(self.storage_state_path),
            "diagnostics_dir": str(self.diagnostics_dir),
            "base_url": self.base_url,
            "bootstrap_url": self.bootstrap_url,
        }

        if self.storage_state_path is None or not self.storage_state_path.exists():
            return SessionHealth(
                status="missing_storage_state",
                is_authenticated=False,
                summary="Configured BPIC storage state file does not exist yet.",
                missing_requirements=["bpic_storage_state_path"],
                diagnostics=diagnostics,
            )

        return SessionHealth(
            status="ready_for_bootstrap",
            is_authenticated=True,
            summary="BPIC motor adapter has the local state required for browser bootstrap.",
            diagnostics=diagnostics,
        )

    def bootstrap_login(
        self,
        *,
        username: str | None = None,
        password: str | None = None,
        wait_for_scan_seconds: int = 180,
        poll_interval_seconds: int = 5,
        progress_callback: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> LoginBootstrapResult:
        def report(stage: str, **payload: Any) -> None:
            if progress_callback is not None:
                progress_callback(stage, payload)

        missing = self.configuration_requirements()
        if missing:
            return LoginBootstrapResult(
                status="not_configured",
                summary="BPIC login bootstrap requires browser and diagnostics paths first.",
                diagnostics={"missing_requirements": missing},
            )
        if self.diagnostics_dir is None:
            return LoginBootstrapResult(
                status="not_configured",
                summary="BPIC login bootstrap requires browser and diagnostics paths first.",
                diagnostics={"missing_requirements": ["bpic_diagnostics_dir"]},
            )

        resolved_username = (username or self.username or "").strip()
        resolved_password = (password or self.password or "").strip()
        if not resolved_username or not resolved_password:
            missing_credentials: list[str] = []
            if not resolved_username:
                missing_credentials.append("bpic_username")
            if not resolved_password:
                missing_credentials.append("bpic_password")
            return LoginBootstrapResult(
                status="missing_credentials",
                summary="BPIC login bootstrap requires username and password.",
                diagnostics={"missing_requirements": missing_credentials},
            )

        assert self.browser_profile_dir is not None
        assert self.storage_state_path is not None
        assert self.diagnostics_dir is not None
        assert self.base_url is not None

        self.browser_profile_dir.mkdir(parents=True, exist_ok=True)
        self.storage_state_path.parent.mkdir(parents=True, exist_ok=True)
        self.diagnostics_dir.mkdir(parents=True, exist_ok=True)

        report(
            "bootstrap_start",
            browser_profile_dir=str(self.browser_profile_dir),
            storage_state_path=str(self.storage_state_path),
            wait_for_scan_seconds=wait_for_scan_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )

        page_screenshot_path = self.diagnostics_dir / "login-page.png"
        page_html_path = self.diagnostics_dir / "login-page.html"
        qr_image_path = self.diagnostics_dir / "login-qr.png"
        qr_share_image_path = self.diagnostics_dir / "login-qr-share.png"
        bootstrap_state_path = self.diagnostics_dir / "login-bootstrap-state.json"

        with sync_playwright() as playwright:
            context = playwright.firefox.launch_persistent_context(
                user_data_dir=str(self.browser_profile_dir),
                headless=True,
                viewport={"width": 1600, "height": 1400},
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(self.base_url, wait_until="networkidle", timeout=120000)

                initial_probe = self._probe_workbench(context)
                if initial_probe["proposal_page_state"] == "workbench_ready":
                    storage_state = context.storage_state(path=str(self.storage_state_path))
                    replay_check = self._probe_storage_state_replay(playwright)
                    self._write_storage_state_summary(
                        storage_state=storage_state,
                        output_path=bootstrap_state_path,
                        extra_diagnostics={**initial_probe, "storage_state_replay": replay_check},
                    )
                    report(
                        "authenticated",
                        storage_state_path=str(self.storage_state_path),
                        bootstrap_state_path=str(bootstrap_state_path),
                        proposal_page_state=initial_probe["proposal_page_state"],
                    )
                    return LoginBootstrapResult(
                        status="authenticated",
                        summary="Existing BPIC browser profile is already authenticated.",
                        storage_state_path=str(self.storage_state_path),
                        diagnostics={
                            "browser_profile_dir": str(self.browser_profile_dir),
                            "bootstrap_state_path": str(bootstrap_state_path),
                            "storage_state_replay": replay_check,
                            **initial_probe,
                        },
                    )

                page.get_by_placeholder("账号").fill(resolved_username)
                page.get_by_placeholder("密码").fill(resolved_password)
                page.locator("#login").click()
                page.locator("#loginQRCode").wait_for(state="visible", timeout=30000)
                page.wait_for_timeout(1500)

                qr_meta = self._capture_qr_artifacts(
                    page=page,
                    qr_image_path=qr_image_path,
                    qr_share_image_path=qr_share_image_path,
                    page_screenshot_path=page_screenshot_path,
                    page_html_path=page_html_path,
                )
                report(
                    "qr_ready",
                    qr_image_path=str(qr_image_path),
                    qr_share_image_path=str(qr_share_image_path),
                    qr_expires_at=qr_meta["qr_expires_at"],
                    page_screenshot_path=str(page_screenshot_path),
                )

                if wait_for_scan_seconds <= 0:
                    return LoginBootstrapResult(
                        status="qr_ready",
                        summary="QR code captured and waiting for scan.",
                        qr_image_path=str(qr_image_path),
                        qr_share_image_path=str(qr_share_image_path),
                        qr_expires_at=qr_meta["qr_expires_at"],
                        page_screenshot_path=str(page_screenshot_path),
                        diagnostics=qr_meta,
                    )

                deadline = time.monotonic() + max(wait_for_scan_seconds, 0)
                report("waiting_for_scan", wait_for_scan_seconds=wait_for_scan_seconds)
                latest_probe: dict[str, Any] = {"proposal_page_state": "awaiting_scan"}
                last_reported_page_state = "awaiting_scan"
                while time.monotonic() < deadline:
                    latest_probe = self._probe_workbench(context)
                    current_login_page_state = _login_page_state(page)
                    if latest_probe["proposal_page_state"] == "workbench_ready":
                        storage_state = context.storage_state(path=str(self.storage_state_path))
                        replay_check = self._probe_storage_state_replay(playwright)
                        self._write_storage_state_summary(
                            storage_state=storage_state,
                            output_path=bootstrap_state_path,
                            extra_diagnostics={**qr_meta, **latest_probe, "storage_state_replay": replay_check},
                        )
                        report(
                            "authenticated",
                            storage_state_path=str(self.storage_state_path),
                            bootstrap_state_path=str(bootstrap_state_path),
                            proposal_page_state=latest_probe["proposal_page_state"],
                            preferred_reuse_mode=(
                                "storage_state_only"
                                if replay_check.get("proposal_page_state") == "workbench_ready"
                                else "profile_plus_storage_state"
                            ),
                        )
                        return LoginBootstrapResult(
                            status="authenticated",
                            summary="BPIC login completed and storage state was exported.",
                            qr_image_path=str(qr_image_path),
                            qr_share_image_path=str(qr_share_image_path),
                            qr_expires_at=qr_meta["qr_expires_at"],
                            storage_state_path=str(self.storage_state_path),
                            page_screenshot_path=str(page_screenshot_path),
                            diagnostics={
                                "browser_profile_dir": str(self.browser_profile_dir),
                                "bootstrap_state_path": str(bootstrap_state_path),
                                "storage_state_replay": replay_check,
                                **qr_meta,
                                **latest_probe,
                            },
                        )
                    if (
                        current_login_page_state != "awaiting_scan"
                        and latest_probe["proposal_page_state"] != last_reported_page_state
                    ):
                        report(
                            "scan_observation",
                            proposal_page_state=latest_probe["proposal_page_state"],
                            proposal_final_url=latest_probe.get("proposal_final_url"),
                            login_page_state=current_login_page_state,
                        )
                        last_reported_page_state = str(latest_probe["proposal_page_state"])
                    page.wait_for_timeout(max(poll_interval_seconds, 1) * 1000)

                report(
                    "scan_timeout",
                    qr_image_path=str(qr_image_path),
                    qr_expires_at=qr_meta["qr_expires_at"],
                    proposal_page_state=latest_probe.get("proposal_page_state"),
                )
                return LoginBootstrapResult(
                    status="qr_ready",
                    summary="QR code captured, but scan completion was not observed within the wait window.",
                    qr_image_path=str(qr_image_path),
                    qr_share_image_path=str(qr_share_image_path),
                    qr_expires_at=qr_meta["qr_expires_at"],
                    page_screenshot_path=str(page_screenshot_path),
                    diagnostics={**qr_meta, **latest_probe},
                )
            finally:
                context.close()

    def open_manual_profile(self, *, target: str = "proposalnew") -> dict[str, Any]:
        missing = self.configuration_requirements()
        if missing:
            return {
                "status": "not_configured",
                "summary": "BPIC manual profile launcher requires browser paths and base URL first.",
                "missing_requirements": missing,
            }

        assert self.browser_profile_dir is not None
        assert self.base_url is not None

        if not self.browser_profile_dir.exists():
            return {
                "status": "missing_profile",
                "summary": "BPIC browser profile does not exist yet. Run bpic-login-bootstrap first.",
                "browser_profile_dir": str(self.browser_profile_dir),
            }

        target_url = self.base_url if target == "home" else _proposalnew_url(self.base_url)

        with sync_playwright() as playwright:
            context = playwright.firefox.launch_persistent_context(
                user_data_dir=str(self.browser_profile_dir),
                headless=False,
                viewport={"width": 1600, "height": 1400},
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(target_url, wait_until="domcontentloaded", timeout=120000)
                page.bring_to_front()
                while context.pages:
                    try:
                        context.pages[0].wait_for_timeout(1000)
                    except PlaywrightError:
                        break
            finally:
                context.close()

        return {
            "status": "opened",
            "summary": "Opened BPIC manual profile.",
            "browser_profile_dir": str(self.browser_profile_dir),
            "target_url": target_url,
        }

    def manual_login_export(self, *, target: str = "home") -> dict[str, Any]:
        missing = self.configuration_requirements()
        if missing:
            return {
                "status": "not_configured",
                "summary": "BPIC manual login export requires browser paths and base URL first.",
                "missing_requirements": missing,
            }

        if self.diagnostics_dir is None:
            return {
                "status": "not_configured",
                "summary": "BPIC manual login export requires diagnostics output directory.",
                "missing_requirements": ["bpic_diagnostics_dir"],
            }

        assert self.browser_profile_dir is not None
        assert self.storage_state_path is not None
        assert self.diagnostics_dir is not None
        assert self.base_url is not None

        self.browser_profile_dir.mkdir(parents=True, exist_ok=True)
        self.storage_state_path.parent.mkdir(parents=True, exist_ok=True)
        self.diagnostics_dir.mkdir(parents=True, exist_ok=True)

        target_url = self.base_url if target == "home" else _proposalnew_url(self.base_url)
        page_screenshot_path = self.diagnostics_dir / "manual-login-page.png"
        page_html_path = self.diagnostics_dir / "manual-login-page.html"
        bootstrap_state_path = self.diagnostics_dir / "login-bootstrap-state.json"

        with sync_playwright() as playwright:
            context = playwright.firefox.launch_persistent_context(
                user_data_dir=str(self.browser_profile_dir),
                headless=False,
                viewport={"width": 1600, "height": 1400},
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(target_url, wait_until="domcontentloaded", timeout=120000)
                page.bring_to_front()
                input("完成登录后请回到终端按回车，程序会开始导出登录态。")
                page.screenshot(path=str(page_screenshot_path), full_page=True)
                page_html_path.write_text(page.content(), encoding="utf-8")

                probe = self._probe_workbench(context)
                if probe["proposal_page_state"] != "workbench_ready":
                    return {
                        "status": "not_authenticated",
                        "summary": "Manual BPIC login export did not detect an authenticated workbench session.",
                        "page_screenshot_path": str(page_screenshot_path),
                        "diagnostics": {
                            "browser_profile_dir": str(self.browser_profile_dir),
                            "page_html_path": str(page_html_path),
                            **probe,
                        },
                    }

                storage_state = context.storage_state(path=str(self.storage_state_path))
                replay_check = self._probe_storage_state_replay(playwright)
                self._write_storage_state_summary(
                    storage_state=storage_state,
                    output_path=bootstrap_state_path,
                    extra_diagnostics={
                        "manual_target_url": target_url,
                        "manual_page_url": page.url,
                        "manual_page_title": page.title(),
                        "manual_page_screenshot_path": str(page_screenshot_path),
                        "manual_page_html_path": str(page_html_path),
                        "storage_state_replay": replay_check,
                        **probe,
                    },
                )
                return {
                    "status": "authenticated",
                    "summary": "Manual BPIC login export completed.",
                    "storage_state_path": str(self.storage_state_path),
                    "page_screenshot_path": str(page_screenshot_path),
                    "diagnostics": {
                        "browser_profile_dir": str(self.browser_profile_dir),
                        "bootstrap_state_path": str(bootstrap_state_path),
                        "storage_state_replay": replay_check,
                        "page_html_path": str(page_html_path),
                        **probe,
                    },
                }
            finally:
                context.close()

    def run_session_keepalive(
        self,
        *,
        interval_seconds: int = 240,
        max_cycles: int | None = None,
        target: str = "proposalnew",
        progress_callback: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        def report(stage: str, **payload: Any) -> None:
            if progress_callback is not None:
                progress_callback(stage, payload)

        missing = self.configuration_requirements()
        if missing:
            return {
                "status": "not_configured",
                "summary": "BPIC keepalive requires browser paths and base URL first.",
                "missing_requirements": missing,
            }

        if self.diagnostics_dir is None:
            return {
                "status": "not_configured",
                "summary": "BPIC keepalive requires diagnostics output directory.",
                "missing_requirements": ["bpic_diagnostics_dir"],
            }

        assert self.browser_profile_dir is not None
        assert self.storage_state_path is not None
        assert self.base_url is not None

        if not self.browser_profile_dir.exists():
            return {
                "status": "missing_profile",
                "summary": "BPIC browser profile does not exist yet. Run bpic-login-bootstrap first.",
                "browser_profile_dir": str(self.browser_profile_dir),
            }

        self.diagnostics_dir.mkdir(parents=True, exist_ok=True)
        self.storage_state_path.parent.mkdir(parents=True, exist_ok=True)

        heartbeat_path = self.diagnostics_dir / "session-keepalive-state.json"
        target_url = self.base_url if target == "home" else _proposalnew_url(self.base_url)
        resolved_interval_seconds = max(int(interval_seconds), 30)
        resolved_max_cycles = max_cycles if max_cycles and max_cycles > 0 else None

        report(
            "keepalive_start",
            browser_profile_dir=str(self.browser_profile_dir),
            storage_state_path=str(self.storage_state_path),
            heartbeat_path=str(heartbeat_path),
            interval_seconds=resolved_interval_seconds,
            target_url=target_url,
            max_cycles=resolved_max_cycles,
        )

        cycle_count = 0
        with sync_playwright() as playwright:
            context = playwright.firefox.launch_persistent_context(
                user_data_dir=str(self.browser_profile_dir),
                headless=True,
                viewport={"width": 1600, "height": 1400},
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(target_url, wait_until="domcontentloaded", timeout=120000)

                while True:
                    cycle_count += 1
                    probe = self._probe_workbench(context)
                    if probe["proposal_page_state"] != "workbench_ready":
                        self._write_keepalive_state(
                            output_path=heartbeat_path,
                            payload={
                                "status": "session_lost",
                                "cycle_count": cycle_count,
                                "interval_seconds": resolved_interval_seconds,
                                "target_url": target_url,
                                "storage_state_path": str(self.storage_state_path),
                                "last_probe": probe,
                            },
                        )
                        report(
                            "session_lost",
                            cycle_count=cycle_count,
                            proposal_page_state=probe["proposal_page_state"],
                            heartbeat_path=str(heartbeat_path),
                        )
                        return {
                            "status": "session_lost",
                            "summary": "BPIC keepalive detected an unauthenticated or degraded session.",
                            "cycle_count": cycle_count,
                            "heartbeat_path": str(heartbeat_path),
                            "storage_state_path": str(self.storage_state_path),
                            "last_probe": probe,
                        }

                    context.storage_state(path=str(self.storage_state_path))
                    self._write_keepalive_state(
                        output_path=heartbeat_path,
                        payload={
                            "status": "heartbeat_ok",
                            "cycle_count": cycle_count,
                            "interval_seconds": resolved_interval_seconds,
                            "target_url": target_url,
                            "storage_state_path": str(self.storage_state_path),
                            "last_probe": probe,
                        },
                    )
                    report(
                        "heartbeat_ok",
                        cycle_count=cycle_count,
                        proposal_page_state=probe["proposal_page_state"],
                        heartbeat_path=str(heartbeat_path),
                    )

                    if resolved_max_cycles is not None and cycle_count >= resolved_max_cycles:
                        return {
                            "status": "completed",
                            "summary": "BPIC session keepalive completed.",
                            "cycle_count": cycle_count,
                            "heartbeat_path": str(heartbeat_path),
                            "storage_state_path": str(self.storage_state_path),
                            "last_probe": probe,
                        }

                    time.sleep(resolved_interval_seconds)
            finally:
                context.close()

    def prepare_case(self, case: IssuanceCase) -> PreparationResult:
        missing_case_fields = [
            field_name for field_name in BPIC_REQUIRED_CASE_FIELDS if field_name not in case.received_materials_json
        ]
        warnings: list[str] = []
        if case.status != CaseStatus.READY_FOR_UNDERWRITING:
            warnings.append(f"case_status={case.status.value}")
        if not case.required_fields_ready:
            warnings.append("required_fields_not_ready")

        if missing_case_fields:
            return PreparationResult(
                status="missing_case_fields",
                summary="Case is missing required BPIC motorcycle materials.",
                missing_case_fields=missing_case_fields,
                warnings=warnings,
                diagnostics={
                    "carrier_code": self.carrier_code,
                    "received_materials": list(case.received_materials_json),
                },
            )

        if warnings:
            return PreparationResult(
                status="blocked",
                summary="Case materials are present but the case is not ready for underwriting yet.",
                warnings=warnings,
                diagnostics={
                    "carrier_code": self.carrier_code,
                    "case_status": case.status.value,
                },
            )

        return PreparationResult(
            status="ready",
            summary="Case contains the minimum materials required for the BPIC motorcycle flow.",
            diagnostics={
                "carrier_code": self.carrier_code,
                "received_materials": list(case.received_materials_json),
            },
        )

    def submit_underwriting(self, case: IssuanceCase) -> UnderwritingResult:
        preparation = self.prepare_case(case)
        if preparation.status != "ready":
            return UnderwritingResult(
                status="blocked",
                summary="BPIC motorcycle underwriting is blocked until case preparation passes.",
                diagnostics={"preparation": preparation.diagnostics, "warnings": preparation.warnings},
            )
        return UnderwritingResult(
            status="not_implemented",
            summary="BPIC motorcycle browser automation has not been implemented yet.",
            diagnostics={"carrier_code": self.carrier_code},
        )

    def fetch_payment_artifact(self, case: IssuanceCase) -> PaymentArtifact | None:
        return None

    def _capture_qr_artifacts(
        self,
        *,
        page: Page,
        qr_image_path: Path,
        qr_share_image_path: Path,
        page_screenshot_path: Path,
        page_html_path: Path,
    ) -> dict[str, Any]:
        qr_locator = page.locator("#loginQRCode")
        qr_img_locator = page.locator("#loginQRCode img")
        qr_title = qr_locator.get_attribute("title")
        qr_expires_at = _iso_expiry_from_qr_title(qr_title)

        page.screenshot(path=str(page_screenshot_path), full_page=True)
        page_html_path.write_text(page.content(), encoding="utf-8")

        if qr_img_locator.count():
            qr_data_url = qr_img_locator.first.get_attribute("src")
            if qr_data_url:
                qr_image_path.write_bytes(_decode_data_url(qr_data_url))
        else:
            qr_locator.screenshot(path=str(qr_image_path))

        _build_qr_share_image(
            qr_image_path=qr_image_path,
            share_image_path=qr_share_image_path,
            qr_expires_at=qr_expires_at,
        )

        return {
            "login_state": "awaiting_scan",
            "qr_title": qr_title,
            "qr_expires_at": qr_expires_at,
            "qr_image_path": str(qr_image_path),
            "qr_share_image_path": str(qr_share_image_path),
            "page_screenshot_path": str(page_screenshot_path),
            "page_html_path": str(page_html_path),
        }

    def _probe_workbench(self, context: Any) -> dict[str, Any]:
        assert self.base_url is not None
        proposal_url = _proposalnew_url(self.base_url)
        probe_page = context.new_page()
        try:
            probe_page.goto(proposal_url, wait_until="networkidle", timeout=120000)
            body_text = _page_text_sample(probe_page)
            has_login_prompt = probe_page.locator("input[placeholder='账号']").count() > 0
            has_qr_prompt = probe_page.locator("#loginQRCode").count() > 0
            proposal_page_state = _classify_page_state(
                title=probe_page.title(),
                final_url=probe_page.url,
                body_text_sample=body_text,
                has_login_prompt=has_login_prompt,
                has_qr_prompt=has_qr_prompt,
            )
            return {
                "proposal_url": proposal_url,
                "proposal_final_url": probe_page.url,
                "proposal_page_state": proposal_page_state,
                "proposal_body_sample": body_text[:800],
                "has_login_prompt": has_login_prompt,
                "has_qr_prompt": has_qr_prompt,
            }
        finally:
            probe_page.close()

    def _probe_storage_state_replay(self, playwright: Playwright) -> dict[str, Any]:
        assert self.storage_state_path is not None
        if not self.storage_state_path.exists():
            return {
                "status": "missing_storage_state",
                "proposal_page_state": "missing_storage_state",
            }

        browser = playwright.firefox.launch(headless=True)
        try:
            replay_context = browser.new_context(storage_state=str(self.storage_state_path), viewport={"width": 1600, "height": 1400})
            try:
                return {
                    "status": "completed",
                    **self._probe_workbench(replay_context),
                }
            finally:
                replay_context.close()
        finally:
            browser.close()

    def _write_storage_state_summary(
        self,
        *,
        storage_state: dict[str, Any],
        output_path: Path,
        extra_diagnostics: dict[str, Any],
    ) -> None:
        cookies = storage_state.get("cookies", []) if isinstance(storage_state, dict) else []
        origins = storage_state.get("origins", []) if isinstance(storage_state, dict) else []
        expiries = [
            float(item["expires"])
            for item in cookies
            if isinstance(item, dict) and isinstance(item.get("expires"), (int, float)) and item["expires"] > 0
        ]
        earliest_cookie_expiry = None
        if expiries:
            earliest_cookie_expiry = datetime.fromtimestamp(min(expiries), tz=timezone.utc).astimezone(HK_TZ).isoformat()

        payload = {
            "generated_at": datetime.now(tz=HK_TZ).isoformat(),
            "storage_state_path": _path_text(self.storage_state_path),
            "browser_profile_dir": _path_text(self.browser_profile_dir),
            "cookie_count": len(cookies),
            "origin_count": len(origins),
            "earliest_cookie_expiry": earliest_cookie_expiry,
            "dependency_analysis": _analyze_storage_state_dependencies(
                storage_state,
                validation_route=_proposalnew_url(self.base_url or ""),
                replay_check=extra_diagnostics.get("storage_state_replay")
                if isinstance(extra_diagnostics.get("storage_state_replay"), dict)
                else None,
            ),
            "diagnostics": extra_diagnostics,
        }
        output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _write_keepalive_state(self, *, output_path: Path, payload: dict[str, Any]) -> None:
        output_path.write_text(
            json.dumps(
                {
                    "generated_at": datetime.now(tz=HK_TZ).isoformat(),
                    **payload,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
