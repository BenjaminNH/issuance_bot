from __future__ import annotations

from pathlib import Path

from issuance_bot.adapters.carrier.bpic_motor import BpicMotorAdapter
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
    )

    adapter = BpicMotorAdapter.from_settings(settings)

    assert adapter.browser_profile_dir == (tmp_path / "browser-profile").resolve()
    assert adapter.storage_state_path == (tmp_path / "state.json").resolve()
    assert adapter.base_url == "https://biz.bpic.com.cn/motor/pspcc/app/#/"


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
