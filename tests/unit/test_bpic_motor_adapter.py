from __future__ import annotations

from pathlib import Path

from issuance_bot.adapters.carrier.bpic_motor.adapter import (
    BpicMotorAdapter,
    _analyze_storage_state_dependencies,
    _build_qr_share_image,
    _classify_page_state,
    _login_page_state,
    _share_expiry_label,
)
from issuance_bot.domain.enums import CaseStatus
from issuance_bot.infra.db.models import IssuanceCase
from issuance_bot.infra.settings import AppSettings


def _case(*, status: CaseStatus = CaseStatus.READY_FOR_UNDERWRITING, received_materials: list[str] | None = None) -> IssuanceCase:
    return IssuanceCase(
        id="case-1",
        source_session_id="wechat_desktop:testbot",
        status=status,
        required_fields_ready=status == CaseStatus.READY_FOR_UNDERWRITING,
        received_materials_json=received_materials or [],
    )


def test_bpic_motor_adapter_reports_missing_configuration() -> None:
    adapter = BpicMotorAdapter()

    health = adapter.check_session()

    assert health.status == "not_configured"
    assert health.is_authenticated is False
    assert "bpic_storage_state_path" in health.missing_requirements


def test_bpic_motor_adapter_builds_from_settings(tmp_path: Path) -> None:
    settings = AppSettings(
        app_data_dir=tmp_path / "var",
        bpic_browser_profile_dir=tmp_path / "browser-profile",
        bpic_storage_state_path=tmp_path / "state.json",
        bpic_base_url="https://biz.bpic.com.cn/motor/pspcc/app/#/",
        bpic_bootstrap_url="http://eservice.ciitc.com.cn/ePolicy/download",
        bpic_username="user-001",
        bpic_password="secret-001",
    )

    adapter = BpicMotorAdapter.from_settings(settings)

    assert adapter.browser_profile_dir == (tmp_path / "browser-profile").resolve()
    assert adapter.storage_state_path == (tmp_path / "state.json").resolve()
    assert adapter.base_url == "https://biz.bpic.com.cn/motor/pspcc/app/#/"
    assert adapter.username == "user-001"
    assert adapter.password == "secret-001"
    assert adapter.diagnostics_dir == (tmp_path / "var" / "diagnostics" / "bpic_motor").resolve()


def test_bpic_motor_adapter_reports_ready_bootstrap_when_state_file_exists(tmp_path: Path) -> None:
    storage_state_path = tmp_path / "state.json"
    storage_state_path.write_text("{}", encoding="utf-8")

    adapter = BpicMotorAdapter(
        browser_profile_dir=tmp_path / "browser-profile",
        storage_state_path=storage_state_path,
        base_url="https://biz.bpic.com.cn/motor/pspcc/app/#/",
        bootstrap_url="http://eservice.ciitc.com.cn/ePolicy/download",
    )

    health = adapter.check_session()

    assert health.status == "ready_for_bootstrap"
    assert health.is_authenticated is True


def test_bpic_motor_adapter_preparation_requires_core_materials() -> None:
    adapter = BpicMotorAdapter()

    preparation = adapter.prepare_case(
        _case(received_materials=["id_card"]),
    )

    assert preparation.status == "missing_case_fields"
    assert preparation.missing_case_fields == ["vehicle_license"]


def test_bpic_motor_adapter_preparation_is_ready_when_core_materials_exist() -> None:
    adapter = BpicMotorAdapter()

    preparation = adapter.prepare_case(
        _case(received_materials=["id_card", "vehicle_license"]),
    )

    assert preparation.status == "ready"


def test_bpic_motor_adapter_submit_underwriting_returns_not_implemented_after_readiness() -> None:
    adapter = BpicMotorAdapter()

    result = adapter.submit_underwriting(
        _case(received_materials=["id_card", "vehicle_license"]),
    )

    assert result.status == "not_implemented"


def test_bpic_motor_adapter_bootstrap_requires_credentials(tmp_path: Path) -> None:
    adapter = BpicMotorAdapter(
        browser_profile_dir=tmp_path / "browser-profile",
        storage_state_path=tmp_path / "state.json",
        diagnostics_dir=tmp_path / "diagnostics",
        base_url="https://biz.bpic.com.cn/motor/pspcc/app/#/",
        bootstrap_url="http://eservice.ciitc.com.cn/ePolicy/download",
    )

    result = adapter.bootstrap_login(wait_for_scan_seconds=0)

    assert result.status == "missing_credentials"
    assert result.summary == "BPIC login bootstrap requires username and password."
    assert result.diagnostics["missing_requirements"] == ["bpic_username", "bpic_password"]


def test_bpic_motor_keepalive_requires_existing_profile(tmp_path: Path) -> None:
    adapter = BpicMotorAdapter(
        browser_profile_dir=tmp_path / "browser-profile",
        storage_state_path=tmp_path / "state.json",
        diagnostics_dir=tmp_path / "diagnostics",
        base_url="https://biz.bpic.com.cn/motor/pspcc/app/#/",
        bootstrap_url="http://eservice.ciitc.com.cn/ePolicy/download",
    )

    result = adapter.run_session_keepalive(max_cycles=1)

    assert result["status"] == "missing_profile"
    assert "Run bpic-login-bootstrap first." in str(result["summary"])


def test_bpic_motor_page_classifier_prefers_login_prompt_over_workbench() -> None:
    state = _classify_page_state(
        title="极速出单系统",
        final_url="https://biz.bpic.com.cn/motor/pspcc/app/#/proposal/proposalnew/",
        body_text_sample="暂存 计算保费 提交核保 车辆 客户 险种",
        has_login_prompt=True,
        has_qr_prompt=False,
    )

    assert state == "login_required"


def test_bpic_motor_storage_state_analysis_surfaces_auth_candidates() -> None:
    analysis = _analyze_storage_state_dependencies(
        {
            "cookies": [
                {"name": "JSESSIONID", "expires": -1},
                {"name": "theme", "expires": 1893456000},
                {"name": "authToken", "expires": 1893456000},
            ],
            "origins": [
                {
                    "origin": "https://biz.bpic.com.cn",
                    "localStorage": [
                        {"name": "userInfo", "value": "{}"},
                        {"name": "theme", "value": "light"},
                    ],
                }
            ],
        },
        validation_route="https://biz.bpic.com.cn/motor/pspcc/app/#/proposal/proposalnew/",
        replay_check={"proposal_page_state": "workbench_ready"},
    )

    assert analysis["cookies"]["auth_candidate_names"] == ["JSESSIONID", "authToken"]
    assert analysis["origins"]["auth_candidate_keys"]["https://biz.bpic.com.cn"] == ["userInfo"]
    assert analysis["recommended_persistence"]["must_save"] == [
        "storage_state.cookies",
        "storage_state.origins.localStorage",
        "browser_profile_dir",
    ]
    assert analysis["recommended_persistence"]["preferred_reuse_mode"] == "storage_state_only"


def test_bpic_motor_share_expiry_label_uses_month_day_and_minute() -> None:
    assert _share_expiry_label("2026-03-26T11:59:41+08:00") == "03-26 11:59"


def test_bpic_motor_builds_qr_share_image(tmp_path: Path) -> None:
    qr_path = tmp_path / "login-qr.png"
    share_path = tmp_path / "login-qr-share.png"

    from PIL import Image

    Image.new("RGB", (160, 160), "white").save(qr_path)

    _build_qr_share_image(
        qr_image_path=qr_path,
        share_image_path=share_path,
        qr_expires_at="2026-03-26T11:59:41+08:00",
    )

    rendered = Image.open(share_path)
    assert share_path.exists()
    assert rendered.width >= 160
    assert rendered.height > 160


def test_bpic_login_page_state_prefers_visible_qr() -> None:
    class _Locator:
        def __init__(self, *, count: int, visible: bool = False) -> None:
            self._count = count
            self._visible = visible

        def count(self) -> int:
            return self._count

        @property
        def first(self) -> "_Locator":
            return self

        def is_visible(self) -> bool:
            return self._visible

    class _Page:
        def locator(self, selector: str) -> _Locator:
            if selector == "#loginQRCode":
                return _Locator(count=1, visible=True)
            if selector == "input[placeholder='账号']":
                return _Locator(count=1)
            raise AssertionError(selector)

    assert _login_page_state(_Page()) == "awaiting_scan"


def test_bpic_login_page_state_detects_login_form_when_qr_hidden() -> None:
    class _Locator:
        def __init__(self, *, count: int, visible: bool = False) -> None:
            self._count = count
            self._visible = visible

        def count(self) -> int:
            return self._count

        @property
        def first(self) -> "_Locator":
            return self

        def is_visible(self) -> bool:
            return self._visible

    class _Page:
        def locator(self, selector: str) -> _Locator:
            if selector == "#loginQRCode":
                return _Locator(count=1, visible=False)
            if selector == "input[placeholder='账号']":
                return _Locator(count=1)
            raise AssertionError(selector)

    assert _login_page_state(_Page()) == "login_form"
