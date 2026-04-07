from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw
from playwright.sync_api import Error as PlaywrightError

from issuance_bot.adapters.carrier.bpic_motor.adapter import (
    BpicMotorAdapter,
    _attempt_bpic_payment_qr_flow,
    _attempt_bpic_premium_calculation,
    _attempt_bpic_underwriting_submission,
    _analyze_storage_state_dependencies,
    _build_qr_share_image,
    _capture_bpic_calculation_feedback,
    _capture_bpic_premium_breakdown,
    _capture_bpic_payment_qr_artifacts,
    _capture_bpic_submission_feedback,
    _capture_bpic_underwrite_result,
    _click_bpic_confirm_payment,
    _click_bpic_payment_query_button,
    _choose_identify_detail_candidate,
    _classify_motorcycle_license_category,
    _classify_page_state,
    _click_first_visible_button,
    _extract_bpic_order_identifiers,
    _handle_shared_account_modal,
    _load_bpic_accident_product_catalog,
    _login_page_state,
    _matches_bpic_lookup_text,
    _motorcycle_vehicle_fields_need_jingyou_fill,
    _normalize_motorcycle_vehicle_profile,
    _parse_bpic_lookup_value,
    _resolve_bpic_accident_package,
    _ensure_typeahead_value,
    _parse_bpic_labeled_amounts,
    _select_bpic_lookup_candidate,
    _select_option_by_label,
    _select_option_by_label_with_retry,
    _share_expiry_label,
    _crop_non_white_region_from_image,
    _current_selected_option_by_selector,
    _set_checkbox_state,
    _sync_bpic_tax_models,
    _capture_bpic_submit_modal_state,
    _wait_for_bpic_saveall_page,
    _wait_for_bpic_save_success,
    _wait_for_select_option_label,
    _wait_for_visible_draft_confirmation,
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
        bpic_accident_products_path=tmp_path / "accident-products.json",
        bpic_base_url="https://biz.bpic.com.cn/motor/pspcc/app/#/",
        bpic_bootstrap_url="http://eservice.ciitc.com.cn/ePolicy/download",
        bpic_username="user-001",
        bpic_password="secret-001",
    )

    adapter = BpicMotorAdapter.from_settings(settings)

    assert adapter.browser_profile_dir == (tmp_path / "browser-profile").resolve()
    assert adapter.storage_state_path == (tmp_path / "state.json").resolve()
    assert adapter.accident_products_path == (tmp_path / "accident-products.json").resolve()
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
    assert preparation.missing_case_fields == ["vehicle_license|vehicle_certificate"]


def test_bpic_motor_adapter_preparation_is_ready_when_core_materials_exist() -> None:
    adapter = BpicMotorAdapter()

    preparation = adapter.prepare_case(
        _case(received_materials=["id_card", "vehicle_license"]),
    )

    assert preparation.status == "ready"


def test_classify_motorcycle_license_category_identifies_light_motorcycle_from_vehicle_model() -> None:
    classification = _classify_motorcycle_license_category(vehicle_model="爱玛AM800DQT-14G电动两轮轻便摩托车")

    assert classification["vehicle_class"] == "light_motorcycle"
    assert classification["license_category_code"] == "M22"
    assert classification["plate_type_label"] == "08-轻便摩托车号牌"
    assert classification["plate_color_label"] == "蓝"
    assert classification["vehicle_class_source"] == "vehicle_model"


def test_classify_motorcycle_license_category_prefers_explicit_m21_signal() -> None:
    classification = _classify_motorcycle_license_category(
        license_category_code="M21",
        vehicle_model="某品牌电动两轮轻便摩托车",
    )

    assert classification["vehicle_class"] == "ordinary_motorcycle"
    assert classification["license_category_code"] == "M21"
    assert classification["plate_type_label"] == "07-两、三轮摩托车号牌"
    assert classification["plate_color_label"] == "黄"
    assert classification["vehicle_class_source"] == "license_category_code"


def test_classify_motorcycle_license_category_defaults_plain_two_wheel_model_to_ordinary() -> None:
    classification = _classify_motorcycle_license_category(vehicle_model="九号JH10000DT-2电动两轮摩托车")

    assert classification["vehicle_class"] == "ordinary_motorcycle"
    assert classification["license_category_code"] == "M21"
    assert classification["vehicle_class_source"] == "vehicle_model"


def test_normalize_motorcycle_vehicle_profile_prefers_jingyou_page_category_over_profile_hint() -> None:
    normalized = _normalize_motorcycle_vehicle_profile(
        vehicle_doc_type="vehicle_certificate",
        vehicle_profile={
            "vehicle_model": "某品牌电动两轮摩托车",
            "license_category_code": "M21",
            "license_category_display": "普通二轮摩托车",
        },
        key_fields={
            "vehicle_model": "某品牌电动两轮轻便摩托车",
            "license_category": "M22轻便二轮摩托车",
            "vehicle_type_tax": "M22轻便二轮摩托车",
        },
    )

    assert normalized["vehicle_class"] == "light_motorcycle"
    assert normalized["license_category_code"] == "M22"
    assert normalized["plate_color_label"] == "蓝"
    assert normalized["plate_type_label"] == "08-轻便摩托车号牌"


def test_motorcycle_vehicle_fields_need_jingyou_fill_detects_missing_runtime_fields() -> None:
    assert _motorcycle_vehicle_fields_need_jingyou_fill(
        {
            "vehicle_unladen_mass": "",
            "approved_passengers_capacity": "2",
            "approved_load": "0",
            "displacement": "0.125",
            "power": "6.6",
        }
    )

    assert not _motorcycle_vehicle_fields_need_jingyou_fill(
        {
            "vehicle_unladen_mass": "103",
            "approved_passengers_capacity": "2",
            "approved_load": "0",
            "displacement": "0.125",
            "power": "6.6",
        }
    )


def test_bpic_motor_adapter_submit_underwriting_returns_not_implemented_after_readiness() -> None:
    adapter = BpicMotorAdapter()

    result = adapter.submit_underwriting(
        _case(received_materials=["id_card", "vehicle_license"]),
    )

    assert result.status == "not_implemented"


def test_parse_bpic_labeled_amounts_extracts_visible_breakdown() -> None:
    parsed = _parse_bpic_labeled_amounts(
        """
        交强险保费 80
        车船税 36
        非车险保费 200
        总金额 316
        """,
    )

    assert parsed["交强险保费"] == "80"
    assert parsed["车船税"] == "36"
    assert parsed["总金额"] == "316"


def test_extract_bpic_order_identifiers_parses_order_and_proposals() -> None:
    identifiers = _extract_bpic_order_identifiers(
        """
        订单号：O431003302026015406
        交强险
        投保单号：TQ123456
        驾意险
        投保单号：TA000001,TA000002
        """,
    )

    assert identifiers["order_no"] == "O431003302026015406"
    assert identifiers["proposal_no_ci"] == "TQ123456"
    assert identifiers["proposal_no_ta_values"] == ["TA000001,TA000002"]


def test_run_motorcycle_payment_qr_delegates_to_live_flags(monkeypatch, tmp_path: Path) -> None:
    adapter = BpicMotorAdapter()
    captured: dict[str, object] = {}

    def _fake_run_motorcycle_draft(self, **kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return {"status": "completed"}

    monkeypatch.setattr(BpicMotorAdapter, "run_motorcycle_draft", _fake_run_motorcycle_draft)

    result = adapter.run_motorcycle_payment_qr(
        data_dir=tmp_path,
        headless=False,
        department_name="dept",
        agent_name="agent",
        handler_name="handler",
        policy_email="bot@example.com",
        postal_code="423000",
        mobile="13800138000",
        include_accident=True,
        accident_amount=200,
    )

    assert result["status"] == "completed"
    assert captured["submit_underwriting"] is True
    assert captured["fetch_payment_qr"] is True
    assert captured["headless"] is False


def test_load_bpic_accident_product_catalog_uses_file_default_amount(tmp_path: Path) -> None:
    config_path = tmp_path / "accident-products.json"
    config_path.write_text(
        """
        {
          "default_amount": 300,
          "packages": [
            {
              "amount": 200,
              "enabled": true,
              "risk_type": "意外险",
              "risk_name": "交通工具综合人身意外伤害保险",
              "product_name": "驾行保障交通工具人身意外伤害保险-湖南摩托车200元",
              "plan_name": "200元版本",
              "quantity": 1
            }
          ]
        }
        """,
        encoding="utf-8",
    )

    catalog = _load_bpic_accident_product_catalog(config_path, fallback_default_amount=200)

    assert catalog["default_amount"] == 300
    assert catalog["packages"][0]["amount"] == 200
    assert catalog["packages"][0]["product_name"] == "驾行保障交通工具人身意外伤害保险-湖南摩托车200元"


def test_load_bpic_accident_product_catalog_falls_back_when_missing(tmp_path: Path) -> None:
    catalog = _load_bpic_accident_product_catalog(
        tmp_path / "missing.json",
        fallback_default_amount=200,
    )

    assert catalog["default_amount"] == 200
    assert catalog["packages"] == []


def test_resolve_bpic_accident_package_uses_default_amount_when_missing() -> None:
    catalog = {
        "default_amount": 200,
        "packages": [
            {
                "amount": 200,
                "enabled": True,
                "risk_type": "意外险",
                "risk_name": "交通工具综合人身意外伤害保险",
                "product_name": "驾行保障交通工具人身意外伤害保险-湖南摩托车200元",
                "plan_name": "200元版本",
                "quantity": 1,
            }
        ],
    }

    resolved = _resolve_bpic_accident_package(catalog, requested_amount=None)

    assert resolved["ok"] is True
    assert resolved["resolved_amount"] == 200
    assert resolved["package"]["plan_name"] == "200元版本"


def test_resolve_bpic_accident_package_reports_pending_amount() -> None:
    catalog = {
        "default_amount": 200,
        "packages": [
            {
                "amount": 200,
                "enabled": True,
                "risk_type": "意外险",
                "risk_name": "交通工具综合人身意外伤害保险",
                "product_name": "驾行保障交通工具人身意外伤害保险-湖南摩托车200元",
                "plan_name": "200元版本",
                "quantity": 1,
            },
            {
                "amount": 300,
                "enabled": False,
                "risk_type": "意外险",
                "risk_name": "",
                "product_name": "",
                "plan_name": "",
                "quantity": 1,
                "note": "待业务确认",
            },
        ],
    }

    resolved = _resolve_bpic_accident_package(catalog, requested_amount=300)

    assert resolved["ok"] is False
    assert resolved["resolved_amount"] == 300
    assert resolved["reason"] == "package_disabled"
    assert resolved["package"]["note"] == "待业务确认"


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


def test_wait_for_visible_draft_confirmation_retries_until_y(monkeypatch, capsys) -> None:
    answers = iter(["", "n", "Y"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

    _wait_for_visible_draft_confirmation()

    captured = capsys.readouterr()
    assert "BPIC 摩托车录单草稿已填写完成" in captured.out
    assert "当前仍保持浏览器打开。确认无误后请输入 Y。" in captured.out


def test_parse_bpic_lookup_value_prefers_code_and_name() -> None:
    assert _parse_bpic_lookup_value("43100008--湖南郴州中心支公司常规业务一部") == (
        "43100008",
        "湖南郴州中心支公司常规业务一部",
    )
    assert _parse_bpic_lookup_value("陈永辉") == (None, "陈永辉")


def test_matches_bpic_lookup_text_accepts_full_or_name_only() -> None:
    assert _matches_bpic_lookup_text(
        "43100008--湖南郴州中心支公司常规业务一部",
        code="43100008",
        name="湖南郴州中心支公司常规业务一部",
    )
    assert _matches_bpic_lookup_text("陈永辉", code="M430203000391", name="陈永辉")
    assert _matches_bpic_lookup_text(
        "43100008--湖南郴州中心支公司常规业务二部",
        code="43100008",
        name="湖南郴州中心支公司常规业务二部",
    )


def test_select_bpic_lookup_candidate_prefers_requested_match() -> None:
    selected = _select_bpic_lookup_candidate(
        [
            {"userCode": "143049625", "userName": "王艳"},
            {"userCode": "143049749", "userName": "陈一男"},
        ],
        requested_value="143049749--陈一男",
        code_key="userCode",
        name_key="userName",
        fallback_first=True,
    )

    assert selected is not None
    assert selected["userCode"] == "143049749"
    assert selected["_match_mode"] == "requested"


def test_select_bpic_lookup_candidate_can_fallback_to_first_available() -> None:
    selected = _select_bpic_lookup_candidate(
        [
            {"userCode": "143049625", "userName": "王艳"},
            {"userCode": "143049722", "userName": "王丽忠"},
        ],
        requested_value="143049749--陈一男",
        code_key="userCode",
        name_key="userName",
        fallback_first=True,
    )

    assert selected is not None
    assert selected["userCode"] == "143049625"
    assert selected["_match_mode"] == "first_available"


def test_choose_identify_detail_candidate_prefers_requested_when_available() -> None:
    selected = _choose_identify_detail_candidate(
        [
            {"detail_code": "00002", "detail_name": "ZYDL", "info_count": 2},
            {"detail_code": "00010", "detail_name": "GRDL", "info_count": 1},
        ],
        preferred_code="00010",
    )

    assert selected is not None
    assert selected["detail_code"] == "00010"


def test_choose_identify_detail_candidate_falls_back_to_first_nonempty() -> None:
    selected = _choose_identify_detail_candidate(
        [
            {"detail_code": "00002", "detail_name": "ZYDL", "info_count": 2},
            {"detail_code": "00010", "detail_name": "GRDL", "info_count": 0},
            {"detail_code": "00007", "detail_name": "JYQT", "info_count": 1},
        ],
        preferred_code="00010",
    )

    assert selected is not None
    assert selected["detail_code"] == "00002"


def test_sync_bpic_tax_models_parses_site_response() -> None:
    class _Page:
        def __init__(self) -> None:
            self.waited_ms: int | None = None

        def evaluate(self, script: str) -> str:
            assert "tax_unladen_mass" in script
            return (
                '{"ok": true, "tax_unladen_mass": "96", "vehicle_unladen_mass": "96", '
                '"tax_payer_identification_code": "431021197512130023", '
                '"tax_payer_identify_number": "431021197512130023", '
                '"invalid_coverage_fields": []}'
            )

        def wait_for_timeout(self, value: int) -> None:
            self.waited_ms = value

    result = _sync_bpic_tax_models(_Page())

    assert result["ok"] is True
    assert result["tax_unladen_mass"] == "96"
    assert result["vehicle_unladen_mass"] == "96"
    assert result["tax_payer_identification_code"] == "431021197512130023"


def test_set_checkbox_state_falls_back_to_dom_update_when_click_does_not_toggle() -> None:
    class _Checkbox:
        def __init__(self) -> None:
            self.checked = False

        def is_checked(self) -> bool:
            return self.checked

        def check(self, force: bool = False) -> None:
            raise PlaywrightError("click did not change state")

        def uncheck(self, force: bool = False) -> None:
            raise PlaywrightError("click did not change state")

        def evaluate(self, script: str, value: bool) -> dict[str, bool]:
            assert "el.checked = nextChecked" in script
            self.checked = bool(value)
            return {"checked": self.checked}

    class _Locator:
        def __init__(self, checkbox: _Checkbox) -> None:
            self._checkbox = checkbox

        def count(self) -> int:
            return 1

        @property
        def first(self) -> _Checkbox:
            return self._checkbox

    class _Page:
        def __init__(self) -> None:
            self.checkbox = _Checkbox()

        def locator(self, selector: str) -> _Locator:
            assert selector == "input[ng-model='products.insureTA']"
            return _Locator(self.checkbox)

        def wait_for_timeout(self, value: int) -> None:
            assert value == 800

    page = _Page()

    applied = _set_checkbox_state(page, "input[ng-model='products.insureTA']", checked=True)

    assert applied is True
    assert page.checkbox.checked is True


def test_select_option_by_label_uses_first_matching_control() -> None:
    class _Option:
        def __init__(self, text: str) -> None:
            self.text = text

        def inner_text(self) -> str:
            return self.text

    class _OptionSet:
        def __init__(self, options: list[_Option]) -> None:
            self.options = options

        def count(self) -> int:
            return len(self.options)

        def nth(self, index: int) -> _Option:
            return self.options[index]

    class _Select:
        def __init__(self, options: list[str]) -> None:
            self.options = [_Option(item) for item in options]
            self.selected_label: str | None = None

        def locator(self, selector: str) -> _OptionSet:
            assert selector == "option"
            return _OptionSet(self.options)

        def select_option(self, *, label: str) -> None:
            self.selected_label = label

    class _LocatorSet:
        def __init__(self, controls: list[_Select]) -> None:
            self.controls = controls

        def count(self) -> int:
            return len(self.controls)

        @property
        def first(self) -> _Select:
            return self.controls[0]

    class _Page:
        def __init__(self) -> None:
            self.controls = [
                _Select(["请选择", "意外险"]),
                _Select(["请选择", "其他险种"]),
            ]
            self.waited_ms: int | None = None

        def locator(self, selector: str) -> _LocatorSet:
            assert selector == "select[ng-model='product.classCode']"
            return _LocatorSet(self.controls)

        def wait_for_timeout(self, value: int) -> None:
            self.waited_ms = value

    page = _Page()

    applied = _select_option_by_label(page, "select[ng-model='product.classCode']", "意外险")

    assert applied is True
    assert page.controls[0].selected_label == "意外险"
    assert page.controls[1].selected_label is None
    assert page.waited_ms == 1800


def test_current_selected_option_by_selector_reads_first_matching_control() -> None:
    class _SelectedOption:
        def __init__(self, text: str) -> None:
            self.text = text

        def inner_text(self) -> str:
            return self.text

    class _SelectedOptionSet:
        def __init__(self, options: list[_SelectedOption]) -> None:
            self.options = options

        def count(self) -> int:
            return len(self.options)

        @property
        def first(self) -> _SelectedOption:
            return self.options[0]

    class _Select:
        def __init__(self, text: str) -> None:
            self.text = text

        def locator(self, selector: str) -> _SelectedOptionSet:
            assert selector == "option:checked"
            return _SelectedOptionSet([_SelectedOption(self.text)])

    class _LocatorSet:
        def __init__(self, controls: list[_Select]) -> None:
            self.controls = controls

        def count(self) -> int:
            return len(self.controls)

        @property
        def first(self) -> _Select:
            return self.controls[0]

    class _Page:
        def locator(self, selector: str) -> _LocatorSet:
            assert selector == "select[ng-model='product.comboCode']"
            return _LocatorSet([_Select("200元版本"), _Select("300元版本")])

    selected = _current_selected_option_by_selector(page=_Page(), selector="select[ng-model='product.comboCode']")

    assert selected == "200元版本"


def test_select_option_by_label_with_retry_clicks_before_reading_options() -> None:
    class _Option:
        def __init__(self, text: str) -> None:
            self.text = text

        def inner_text(self) -> str:
            return self.text

    class _OptionSet:
        def __init__(self, select: "_Select") -> None:
            self.select = select

        def count(self) -> int:
            return len(self.select.current_options)

        def nth(self, index: int) -> _Option:
            return _Option(self.select.current_options[index])

    class _Select:
        def __init__(self) -> None:
            self.clicked = False
            self.selected_label: str | None = None

        @property
        def current_options(self) -> list[str]:
            return ["请选择", "意外险"] if self.clicked else ["请选择"]

        def click(self, force: bool = False) -> None:
            self.clicked = True

        def locator(self, selector: str) -> _OptionSet:
            assert selector == "option"
            return _OptionSet(self)

        def select_option(self, *, label: str) -> None:
            self.selected_label = label

    class _LocatorSet:
        def __init__(self, control: _Select) -> None:
            self.control = control

        def count(self) -> int:
            return 1

        @property
        def first(self) -> _Select:
            return self.control

    class _Page:
        def __init__(self) -> None:
            self.control = _Select()
            self.wait_calls: list[int] = []

        def locator(self, selector: str) -> _LocatorSet:
            assert selector == "select[ng-model='product.classCode']"
            return _LocatorSet(self.control)

        def wait_for_timeout(self, value: int) -> None:
            self.wait_calls.append(value)

    page = _Page()

    result = _select_option_by_label_with_retry(page, "select[ng-model='product.classCode']", "意外险")

    assert result["ok"] is True
    assert page.control.selected_label == "意外险"
    assert page.wait_calls == [900, 900]


def test_select_option_by_label_with_retry_matches_labels_ignoring_quotes() -> None:
    class _Option:
        def __init__(self, text: str) -> None:
            self.text = text

        def inner_text(self) -> str:
            return self.text

    class _OptionSet:
        def __init__(self, options: list[str]) -> None:
            self.options = [_Option(item) for item in options]

        def count(self) -> int:
            return len(self.options)

        def nth(self, index: int) -> _Option:
            return self.options[index]

    class _Select:
        def __init__(self) -> None:
            self.selected_label: str | None = None

        def click(self, force: bool = False) -> None:
            return None

        def locator(self, selector: str) -> _OptionSet:
            assert selector == "option"
            return _OptionSet(
                [
                    "请选择",
                    "“驾行保障”交通工具人身意外伤害保险-湖南摩托车200元",
                ]
            )

        def select_option(self, *, label: str) -> None:
            self.selected_label = label

    class _LocatorSet:
        def __init__(self, control: _Select) -> None:
            self.control = control

        def count(self) -> int:
            return 1

        @property
        def first(self) -> _Select:
            return self.control

    class _Page:
        def __init__(self) -> None:
            self.control = _Select()

        def locator(self, selector: str) -> _LocatorSet:
            assert selector == "select[ng-model='product.productKey']"
            return _LocatorSet(self.control)

        def wait_for_timeout(self, value: int) -> None:
            return None

    page = _Page()

    result = _select_option_by_label_with_retry(
        page,
        "select[ng-model='product.productKey']",
        "驾行保障交通工具人身意外伤害保险-湖南摩托车200元",
    )

    assert result["ok"] is True
    assert result["matched_option"] == "“驾行保障”交通工具人身意外伤害保险-湖南摩托车200元"
    assert page.control.selected_label == "“驾行保障”交通工具人身意外伤害保险-湖南摩托车200元"


def test_ensure_typeahead_value_skips_when_current_value_already_matches() -> None:
    class _Input:
        def input_value(self) -> str:
            return "湖南省"

        def get_attribute(self, name: str) -> str | None:
            assert name == "value"
            return "湖南省"

    class _Locator:
        def count(self) -> int:
            return 1

        @property
        def first(self) -> _Input:
            return _Input()

    class _Page:
        def locator(self, selector: str) -> _Locator:
            assert selector == "input[ng-model='proposal.customer.policyHolder.address1Name']"
            return _Locator()

    page = _Page()

    result = _ensure_typeahead_value(
        page,
        input_selector="input[ng-model='proposal.customer.policyHolder.address1Name']",
        value="湖南省",
    )

    assert result["ok"] is True
    assert result["reason"] == "already_selected"
    assert result["selected"] == "湖南省"


def test_wait_for_bpic_save_success_prefers_dialog_message() -> None:
    class _Body:
        def inner_text(self, timeout: int | None = None) -> str:
            return ""

    class _Page:
        def locator(self, selector: str) -> _Body:
            assert selector == "body"
            return _Body()

        def wait_for_timeout(self, value: int) -> None:
            return None

    result = _wait_for_bpic_save_success(
        page=_Page(),
        dialogs=[{"type": "alert", "message": "暂存成功"}],
        dialog_start_index=0,
        timeout_ms=1000,
    )

    assert result["ok"] is True
    assert result["reason"] == "dialog_success"
    assert "暂存成功" in result["message"]


def test_wait_for_bpic_save_success_accepts_saveall_result_page() -> None:
    class _Body:
        def inner_text(self, timeout: int | None = None) -> str:
            return "存储结果 非车信息暂存成功"

    class _Page:
        def locator(self, selector: str) -> _Body:
            assert selector == "body"
            return _Body()

        def wait_for_timeout(self, value: int) -> None:
            return None

    result = _wait_for_bpic_save_success(
        page=_Page(),
        dialogs=[],
        dialog_start_index=0,
        timeout_ms=1000,
    )

    assert result["ok"] is True
    assert result["reason"] == "saveall_result_success"
    assert result["message"] == "非车信息暂存成功"


def test_capture_bpic_submit_modal_state_reads_success_modal() -> None:
    class _Page:
        def evaluate(self, script: str) -> str:
            assert "submit_display_mode" in script
            return (
                '{"submit_flag":"save","submit_display_mode":"SUCCESS",'
                '"order_no":"T202604050001","confirm_button_visible":true,'
                '"body_has_order_label":true,"body_has_success_label":true}'
            )

    result = _capture_bpic_submit_modal_state(_Page())

    assert result["submit_flag"] == "save"
    assert result["submit_display_mode"] == "SUCCESS"
    assert result["order_no"] == "T202604050001"


def test_capture_bpic_premium_breakdown_reads_visible_amounts() -> None:
    class _Page:
        def evaluate(self, script: str) -> dict[str, str]:
            assert "交强险保费" in script
            return {"交强险保费": "80", "总金额": "316"}

    result = _capture_bpic_premium_breakdown(_Page())

    assert result["交强险保费"] == "80"
    assert result["总金额"] == "316"


def test_capture_bpic_submission_feedback_collects_order_and_proposals(monkeypatch) -> None:
    class _Body:
        def inner_text(self, timeout: int | None = None) -> str:
            return "订单号：O431003302026015406 投保单号：TQ123456"

    class _Page:
        def locator(self, selector: str) -> _Body:
            assert selector == "body"
            return _Body()

    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_submit_modal_state",
        lambda page: {"submit_flag": "submit", "submit_display_mode": "SUCCESS", "order_no": "O431003302026015406"},
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_visible_modal_text",
        lambda page: "交强险 投保单号：TQ123456",
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_underwrite_result",
        lambda page: {
            "submit_flag": "submit",
            "submit_display_mode": "SUCCESS",
            "order_no": "O431003302026015406",
            "proposal_numbers": {"ci": "TQ123456"},
            "submit_messages": {},
        },
    )

    result = _capture_bpic_submission_feedback(_Page(), dialogs=[], dialog_start_index=0)

    assert result["outcome"] == "submitted"
    assert result["order_no"] == "O431003302026015406"
    assert result["proposal_numbers"]["ci"] == "TQ123456"
    assert result["likely_submitted"] is True


def test_capture_bpic_calculation_feedback_flags_duplicate_hint() -> None:
    class _Body:
        def inner_text(self, timeout: int | None = None) -> str:
            return "重复投保提示 该车辆已投保"

    class _Page:
        def locator(self, selector: str) -> _Body:
            assert selector == "body"
            return _Body()

        def evaluate(self, script: str) -> str:
            if "submit_display_mode" in script:
                return (
                    '{"submit_flag":"","submit_display_mode":"",'
                    '"order_no":"","confirm_button_visible":false,'
                    '"body_has_order_label":false,"body_has_success_label":false}'
                )
            raise AssertionError("unexpected script")

    result = _capture_bpic_calculation_feedback(
        _Page(),
        dialogs=[{"type": "alert", "message": "重复投保，系统已存在保单"}],
        dialog_start_index=0,
    )

    assert result["outcome"] == "duplicate_hint"
    assert result["likely_data_correct"] is True
    assert result["possible_duplicate_hint"] is True
    assert any("重复投保" in item for item in result["duplicate_hint_texts"])


def test_capture_bpic_calculation_feedback_collects_validation_feedback() -> None:
    class _Body:
        def inner_text(self, timeout: int | None = None) -> str:
            return "投保人邮箱不能为空"

    class _Page:
        def locator(self, selector: str) -> _Body:
            assert selector == "body"
            return _Body()

        def evaluate(self, script: str) -> str:
            if "submit_display_mode" in script:
                return (
                    '{"submit_flag":"","submit_display_mode":"",'
                    '"order_no":"","confirm_button_visible":false,'
                    '"body_has_order_label":false,"body_has_success_label":false}'
                )
            raise AssertionError("unexpected script")

    result = _capture_bpic_calculation_feedback(
        _Page(),
        dialogs=[],
        dialog_start_index=0,
    )

    assert result["outcome"] == "validation_feedback"
    assert result["likely_data_correct"] is False
    assert "投保人邮箱不能为空" in result["validation_feedback_texts"]


def test_wait_for_bpic_save_success_accepts_submit_modal_success() -> None:
    class _Body:
        def inner_text(self, timeout: int | None = None) -> str:
            return ""

    class _Page:
        def locator(self, selector: str) -> _Body:
            assert selector == "body"
            return _Body()

        def wait_for_timeout(self, value: int) -> None:
            return None

        def evaluate(self, script: str) -> str:
            assert "submit_display_mode" in script
            return (
                '{"submit_flag":"save","submit_display_mode":"SUCCESS",'
                '"order_no":"T202604050001","confirm_button_visible":true,'
                '"body_has_order_label":true,"body_has_success_label":true}'
            )

    result = _wait_for_bpic_save_success(
        page=_Page(),
        dialogs=[],
        dialog_start_index=0,
        timeout_ms=1000,
    )

    assert result["ok"] is True
    assert result["reason"] == "submit_modal_success"
    assert result["modal_state"]["order_no"] == "T202604050001"


def test_wait_for_bpic_save_success_accepts_order_number_modal_without_scope_flags() -> None:
    class _Body:
        def inner_text(self, timeout: int | None = None) -> str:
            return ""

    class _Page:
        def locator(self, selector: str) -> _Body:
            assert selector == "body"
            return _Body()

        def wait_for_timeout(self, value: int) -> None:
            return None

        def evaluate(self, script: str) -> str:
            assert "submit_display_mode" in script
            return (
                '{"submit_flag":"","submit_display_mode":"",'
                '"order_no":"O431003302026015308","confirm_button_visible":true,'
                '"body_has_order_label":true,"body_has_success_label":true}'
            )

    result = _wait_for_bpic_save_success(
        page=_Page(),
        dialogs=[],
        dialog_start_index=0,
        timeout_ms=1000,
    )

    assert result["ok"] is True
    assert result["reason"] == "submit_modal_order_success"
    assert result["modal_state"]["order_no"] == "O431003302026015308"


def test_attempt_bpic_premium_calculation_skips_when_button_not_ready(monkeypatch) -> None:
    class _Button:
        def click(self) -> None:
            raise AssertionError("calculate button should not be clicked when state is not ready")

    class _Locator:
        @property
        def first(self) -> _Button:
            return _Button()

    class _Page:
        def locator(self, selector: str) -> _Locator:
            assert selector == "button[ng-click='calculate();queryQuoteList()']"
            return _Locator()

    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_calculation_state",
        lambda page: {"calculate_disabled": True, "calculate_overlay_visible": True, "is_calculate": False},
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._collect_visible_warning_lines",
        lambda page: ["商业险未勾选，无法计算"],
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_submit_modal_state",
        lambda page: {},
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._page_text_sample",
        lambda page, limit=1000: "计算保费按钮不可用",
    )

    result = _attempt_bpic_premium_calculation(_Page(), dialogs=[], dialog_start_index=0)

    assert result["attempted"] is False
    assert result["reason"] == "calculate_not_ready"
    assert result["warnings"] == ["商业险未勾选，无法计算"]


def test_attempt_bpic_premium_calculation_clicks_and_captures_warning_feedback(monkeypatch) -> None:
    state_calls = iter(
        [
            {"calculate_disabled": False, "calculate_overlay_visible": False, "is_calculate": False},
            {"calculate_disabled": False, "calculate_overlay_visible": False, "is_calculate": False},
        ]
    )

    class _Button:
        def click(self) -> None:
            return None

    class _Locator:
        @property
        def first(self) -> _Button:
            return _Button()

    class _Page:
        def locator(self, selector: str) -> _Locator:
            assert selector == "button[ng-click='calculate();queryQuoteList()']"
            return _Locator()

        def wait_for_timeout(self, value: int) -> None:
            return None

    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_calculation_state",
        lambda page: next(state_calls),
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._collect_visible_warning_lines",
        lambda page: ["重复投保提示"],
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_submit_modal_state",
        lambda page: {},
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._page_text_sample",
        lambda page, limit=1000: "重复投保提示",
    )

    result = _attempt_bpic_premium_calculation(_Page(), dialogs=[], dialog_start_index=0, timeout_ms=1000)

    assert result["attempted"] is True
    assert result["clicked"] is True
    assert result["reason"] == "warning_feedback"
    assert result["warnings"] == ["重复投保提示"]


def test_attempt_bpic_premium_calculation_waits_until_timeout_when_still_calculating(monkeypatch) -> None:
    state_calls = iter(
        [
            {"calculate_disabled": False, "calculate_overlay_visible": False, "is_calculate": False},
            {"calculate_disabled": False, "calculate_overlay_visible": False, "is_calculate": False},
        ]
    )

    class _Button:
        def click(self) -> None:
            return None

    class _Locator:
        @property
        def first(self) -> _Button:
            return _Button()

    class _Page:
        def locator(self, selector: str) -> _Locator:
            assert selector == "button[ng-click='calculate();queryQuoteList()']"
            return _Locator()

        def wait_for_timeout(self, value: int) -> None:
            return None

    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_calculation_state",
        lambda page: next(state_calls),
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._collect_visible_warning_lines",
        lambda page: [],
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_submit_modal_state",
        lambda page: {},
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._page_text_sample",
        lambda page, limit=1000: "保费计算\n正在努力计算保费...",
    )

    result = _attempt_bpic_premium_calculation(_Page(), dialogs=[], dialog_start_index=0, timeout_ms=1000)

    assert result["attempted"] is True
    assert result["clicked"] is True
    assert result["reason"] == "timeout_waiting_final_feedback"
    assert result["feedback"]["outcome"] == "calculating_in_progress"


def test_attempt_bpic_underwriting_submission_waits_for_final_success(monkeypatch) -> None:
    state_calls = iter(
        [
            {"submit_disabled": False, "submit_overlay_visible": False, "is_calculate": True},
            {"submit_disabled": False, "submit_overlay_visible": False, "is_calculate": True},
        ]
    )

    class _Button:
        def click(self) -> None:
            return None

    class _Locator:
        @property
        def first(self) -> _Button:
            return _Button()

    class _Page:
        def locator(self, selector: str) -> _Locator:
            assert selector == "button[ng-click='submit()']"
            return _Locator()

        def wait_for_timeout(self, value: int) -> None:
            return None

    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_calculation_state",
        lambda page: next(state_calls),
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_premium_breakdown",
        lambda page: {"总金额": "316"},
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_submission_feedback",
        lambda page, dialogs, dialog_start_index: {
            "outcome": "submitted",
            "order_no": "O431003302026015406",
            "proposal_numbers": {"ci": "TQ123456"},
        },
    )

    result = _attempt_bpic_underwriting_submission(_Page(), dialogs=[], dialog_start_index=0, timeout_ms=1000)

    assert result["attempted"] is True
    assert result["clicked"] is True
    assert result["reason"] == "submitted"
    assert result["feedback"]["order_no"] == "O431003302026015406"


def test_attempt_bpic_underwriting_submission_ignores_overlay_when_button_enabled(monkeypatch) -> None:
    state_calls = iter(
        [
            {"submit_disabled": False, "submit_overlay_visible": True, "is_calculate": False},
            {"submit_disabled": False, "submit_overlay_visible": True, "is_calculate": False},
        ]
    )

    class _Button:
        def click(self) -> None:
            return None

    class _Locator:
        @property
        def first(self) -> _Button:
            return _Button()

    class _Page:
        def locator(self, selector: str) -> _Locator:
            assert selector == "button[ng-click='submit()']"
            return _Locator()

        def wait_for_timeout(self, value: int) -> None:
            return None

    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_calculation_state",
        lambda page: next(state_calls),
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_premium_breakdown",
        lambda page: {"总金额": "316"},
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_submission_feedback",
        lambda page, dialogs, dialog_start_index: {
            "outcome": "submitted",
            "order_no": "O431003302026015406",
            "proposal_numbers": {"ci": "TQ123456"},
        },
    )

    result = _attempt_bpic_underwriting_submission(_Page(), dialogs=[], dialog_start_index=0, timeout_ms=1000)

    assert result["attempted"] is True
    assert result["clicked"] is True
    assert result["reason"] == "submitted"


def test_attempt_bpic_underwriting_submission_skips_when_button_disabled(monkeypatch) -> None:
    class _Page:
        pass

    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_calculation_state",
        lambda page: {"submit_disabled": True, "submit_overlay_visible": False, "is_calculate": True},
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_premium_breakdown",
        lambda page: {"总金额": "316"},
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_submission_feedback",
        lambda page, dialogs, dialog_start_index: {
            "outcome": "no_feedback",
            "order_no": "",
            "proposal_numbers": {},
        },
    )

    result = _attempt_bpic_underwriting_submission(_Page(), dialogs=[], dialog_start_index=0, timeout_ms=1000)

    assert result["attempted"] is False
    assert result["clicked"] is False
    assert result["reason"] == "submit_not_ready"


def test_attempt_bpic_underwriting_submission_surfaces_modal_feedback_when_click_blocked(monkeypatch) -> None:
    class _Button:
        def click(self) -> None:
            raise PlaywrightError("modal intercepts pointer events")

    class _Locator:
        @property
        def first(self) -> _Button:
            return _Button()

    class _Page:
        def locator(self, selector: str) -> _Locator:
            assert selector == "button[ng-click='submit()']"
            return _Locator()

    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_calculation_state",
        lambda page: {"submit_disabled": False, "submit_overlay_visible": True, "is_calculate": False},
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_premium_breakdown",
        lambda page: {"总金额": "316"},
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_submission_feedback",
        lambda page, dialogs, dialog_start_index: {
            "outcome": "order_hint",
            "order_no": "O431003302026015679",
            "proposal_numbers": {},
        },
    )

    result = _attempt_bpic_underwriting_submission(_Page(), dialogs=[], dialog_start_index=0, timeout_ms=1000)

    assert result["attempted"] is False
    assert result["clicked"] is False
    assert result["reason"] == "submit_blocked_by_modal_feedback"
    assert result["feedback"]["outcome"] == "order_hint"


def test_click_first_visible_button_exact_match_ignores_partial_menu_text() -> None:
    clicked: list[str] = []

    class _Candidate:
        def __init__(self, text: str) -> None:
            self._text = text

        def inner_text(self) -> str:
            return self._text

        def is_visible(self) -> bool:
            return True

        def click(self) -> None:
            clicked.append(self._text)

    class _Locator:
        def __init__(self, candidates: list[_Candidate]) -> None:
            self._candidates = candidates

        def count(self) -> int:
            return len(self._candidates)

        def nth(self, index: int) -> _Candidate:
            return self._candidates[index]

    class _Root:
        def locator(self, selector: str) -> _Locator:
            assert selector == "button, input[type='button'], input[type='submit']"
            return _Locator([_Candidate("综合查询"), _Candidate("查询")])

    result = _click_first_visible_button(
        _Root(),
        labels=("查询",),
        selector="button, input[type='button'], input[type='submit']",
        exact_match=True,
    )

    assert result["ok"] is True
    assert result["label"] == "查询"
    assert clicked == ["查询"]


def test_click_bpic_payment_query_button_prefers_query_form_anchor() -> None:
    clicked: list[str] = []

    class _Node:
        def __init__(self, text: str, *, visible: bool = True, anchor: "_Node | None" = None) -> None:
            self._text = text
            self._visible = visible
            self._anchor = anchor

        def inner_text(self) -> str:
            return self._text

        def is_visible(self) -> bool:
            return self._visible

        def click(self, force: bool = False) -> None:
            assert force is True
            clicked.append(self._text)

        def locator(self, selector: str) -> "_Locator":
            assert selector == "xpath=ancestor::a[1]"
            return _Locator([self._anchor] if self._anchor is not None else [])

        def evaluate(self, script: str) -> bool:
            return True

    class _Locator:
        def __init__(self, nodes: list[_Node]) -> None:
            self._nodes = nodes

        def count(self) -> int:
            return len(self._nodes)

        def nth(self, index: int) -> _Node:
            return self._nodes[index]

        @property
        def first(self) -> _Node:
            return self._nodes[0]

    anchor = _Node("查询")
    button = _Node("查询", anchor=anchor)

    class _Page:
        def locator(self, selector: str) -> _Locator:
            if selector == "form:has(input[placeholder='订单号']) a div.btn":
                return _Locator([button])
            if selector == "form:has(input[placeholder='订单号']) div.btn":
                return _Locator([])
            if selector == "form:has(input[placeholder='订单号']) a":
                return _Locator([])
            raise AssertionError(selector)

    result = _click_bpic_payment_query_button(_Page())

    assert result["ok"] is True
    assert result["selector"] == "form:has(input[placeholder='订单号']) a div.btn"
    assert clicked == ["查询"]


def test_click_bpic_confirm_payment_falls_back_to_dom_click(monkeypatch) -> None:
    class _Page:
        def evaluate(self, script: str) -> dict[str, object]:
            assert "确认支付" in script
            return {"ok": True, "label": "确认支付", "strategy": "dom_click"}

    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._click_first_visible_button",
        lambda root, *, labels, selector, exact_match=False: {"ok": False, "reason": "button_not_found"},
    )

    result = _click_bpic_confirm_payment(_Page())

    assert result["ok"] is True
    assert result["strategy"] == "dom_click"


def test_capture_bpic_payment_qr_artifacts_supports_inline_payment_page_image(monkeypatch, tmp_path: Path) -> None:
    shared: dict[str, object] = {}

    class _Node:
        def __init__(self, *, visible: bool = True) -> None:
            self._visible = visible

        def is_visible(self) -> bool:
            return self._visible

        def screenshot(self, *, path: str) -> None:
            Path(path).write_bytes(b"share")

    class _Locator:
        def __init__(self, nodes: list[_Node]) -> None:
            self._nodes = nodes

        def count(self) -> int:
            return len(self._nodes)

        @property
        def first(self) -> _Node:
            return self._nodes[0]

    class _Page:
        url = "https://biz.bpic.com.cn/pubsrv/ecpay/payment/order/select/orderNo"

        def screenshot(self, *, path: str, full_page: bool) -> None:
            Path(path).write_bytes(b"page")

        def content(self) -> str:
            return "<html><div id='qrcode_left'><img src='data:image/png;base64,QUJDRA==' /></div></html>"

        def evaluate(self, script: str) -> str:
            assert "data:image/" in script
            return "data:image/png;base64,QUJDRA=="

        def locator(self, selector: str) -> _Locator:
            if selector == ".qrcode_all":
                return _Locator([_Node()])
            return _Locator([])

    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._build_qr_share_image",
        lambda qr_image_path, share_image_path, qr_expires_at: shared.update(
            {
                "qr_image_path": str(qr_image_path),
                "share_image_path": str(share_image_path),
                "qr_expires_at": qr_expires_at,
            }
        ),
    )

    result = _capture_bpic_payment_qr_artifacts(
        _Page(),
        qr_image_path=tmp_path / "payment-qr.png",
        qr_share_image_path=tmp_path / "payment-qr-share.png",
        page_screenshot_path=tmp_path / "payment-qr-page.png",
        page_html_path=tmp_path / "payment-qr-page.html",
        last_pay_deadline="2026-04-07 23:59:59",
    )

    assert result["ok"] is True
    assert result["qr_source"] == "data_url"
    assert result["qr_share_source"] == ".qrcode_all"
    assert (tmp_path / "payment-qr.png").read_bytes() == b"ABCD"
    assert (tmp_path / "payment-qr-share.png").read_bytes() == b"share"
    assert shared == {}


def test_crop_non_white_region_from_image_trims_payment_card_whitespace(tmp_path: Path) -> None:
    source = tmp_path / "page.png"
    target = tmp_path / "cropped.png"
    image = Image.new("RGB", (200, 200), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((60, 40, 140, 120), fill="navy")
    image.save(source)

    ok = _crop_non_white_region_from_image(source_image_path=source, target_image_path=target, padding=0)

    assert ok is True
    cropped = Image.open(target)
    assert cropped.size == (81, 81)


def test_click_first_visible_button_uses_input_value_when_inner_text_empty() -> None:
    clicked: list[str] = []

    class _Candidate:
        def inner_text(self) -> str:
            return ""

        def is_visible(self) -> bool:
            return True

        def get_attribute(self, name: str) -> str | None:
            if name == "value":
                return "确认支付"
            return None

        def click(self) -> None:
            clicked.append("确认支付")

    class _Locator:
        def count(self) -> int:
            return 1

        def nth(self, index: int) -> _Candidate:
            assert index == 0
            return _Candidate()

    class _Root:
        def locator(self, selector: str) -> _Locator:
            assert selector == "button, a, input[type='button']"
            return _Locator()

    result = _click_first_visible_button(_Root(), labels=("确认支付",), exact_match=True)

    assert result["ok"] is True
    assert result["label"] == "确认支付"
    assert clicked == ["确认支付"]


def test_attempt_bpic_payment_qr_flow_calls_payment_query_helper(monkeypatch, tmp_path: Path) -> None:
    query_clicked: list[bool] = []

    class _PageContext:
        def __init__(self, page: "_Page") -> None:
            self.pages = [page]

        def new_page(self) -> "_Page":
            return self.pages[-1]

    class _Page:
        def __init__(self) -> None:
            self.url = "https://biz.bpic.com.cn/motor/pspcc/app/#/paymentSearch/online/proposal/"
            self.context = _PageContext(self)

        def goto(self, url: str, wait_until: str, timeout: int) -> None:
            self.url = url

        def wait_for_timeout(self, value: int) -> None:
            return None

        def close(self) -> None:
            return None

    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._attach_dialog_collector",
        lambda page, dialogs: None,
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._capture_bpic_payment_page_state",
        lambda page: {"page_url": page.url},
    )
    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._set_input_value",
        lambda page, selector, value: True,
    )

    monkeypatch.setattr(
        "issuance_bot.adapters.carrier.bpic_motor.adapter._click_bpic_payment_query_button",
        lambda page: query_clicked.append(True) or {"ok": False, "reason": "button_not_found"},
    )

    result = _attempt_bpic_payment_qr_flow(
        _Page(),
        base_url="https://biz.bpic.com.cn/motor/pspcc/app/#/proposal/proposalnew/",
        order_no="O431003302026015417",
        proposal_no="5431003302026003667",
        output_dir=tmp_path,
        dialogs=[],
    )

    assert query_clicked == [True]
    assert result["ok"] is False
    assert result["reason"] == "payment_query_not_found"


def test_wait_for_bpic_saveall_page_detects_ready_form() -> None:
    class _Node:
        def __init__(self, *, attr_value: str | None = None) -> None:
            self.attr_value = attr_value

        def wait_for(self, *, state: str, timeout: int) -> None:
            assert state == "visible"
            assert timeout == 12000

        def get_attribute(self, name: str) -> str | None:
            assert name == "action"
            return self.attr_value

    class _Locator:
        def __init__(self, *, count: int, node: _Node | None = None) -> None:
            self._count = count
            self._node = node or _Node()

        def count(self) -> int:
            return self._count

        @property
        def first(self) -> _Node:
            return self._node

    class _Page:
        url = "https://esales.bpic.com.cn/viewserver/saveAll"

        def wait_for_load_state(self, state: str, timeout: int) -> None:
            assert state == "domcontentloaded"
            assert timeout == 12000

        def locator(self, selector: str) -> _Locator:
            if selector == "form[name='frm']":
                return _Locator(count=1, node=_Node(attr_value="//esales.bpic.com.cn/dataplatform/saveAllOrder/abc"))
            if selector in {"#subb", "#addrprovince"}:
                return _Locator(count=1)
            raise AssertionError(selector)

        def wait_for_timeout(self, value: int) -> None:
            assert value == 1200

        def title(self) -> str:
            return "填写信息页"

    result = _wait_for_bpic_saveall_page(_Page())

    assert result["ok"] is True
    assert result["reason"] == "saveall_page_ready"
    assert result["form_action"] == "//esales.bpic.com.cn/dataplatform/saveAllOrder/abc"


def test_wait_for_select_option_label_detects_target() -> None:
    class _Option:
        def __init__(self, text: str) -> None:
            self.text = text

        def inner_text(self) -> str:
            return self.text

    class _OptionSet:
        def __init__(self, texts: list[str]) -> None:
            self.texts = texts

        def count(self) -> int:
            return len(self.texts)

        def nth(self, index: int) -> _Option:
            return _Option(self.texts[index])

    class _Control:
        def __init__(self, texts: list[str]) -> None:
            self.texts = texts

        def locator(self, selector: str) -> _OptionSet:
            assert selector == "option"
            return _OptionSet(self.texts)

    class _Locator:
        def __init__(self, texts: list[str]) -> None:
            self.texts = texts

        def count(self) -> int:
            return 1

        @property
        def first(self) -> _Control:
            return _Control(self.texts)

    class _Page:
        def locator(self, selector: str) -> _Locator:
            assert selector == "#addrcity"
            return _Locator(["请选择", "长沙市", "郴州市"])

        def wait_for_timeout(self, value: int) -> None:
            return None

    result = _wait_for_select_option_label(_Page(), "#addrcity", "郴州市", timeout_ms=1000, poll_ms=100)

    assert result["ok"] is True
    assert result["reason"] == "option_available"
    assert "郴州市" in result["options"]


def test_bpic_shared_account_modal_clicks_confirm_button() -> None:
    class _Button:
        def __init__(self, *, label: str, ng_click: str | None = None) -> None:
            self.label = label
            self.ng_click = ng_click
            self.clicked = False

        def is_visible(self) -> bool:
            return True

        def inner_text(self) -> str:
            return self.label

        def get_attribute(self, name: str) -> str | None:
            if name == "value":
                return self.label
            if name == "ng-click":
                return self.ng_click
            return None

        def click(self) -> None:
            self.clicked = True

    class _ButtonSet:
        def __init__(self, buttons: list[_Button]) -> None:
            self.buttons = buttons

        def count(self) -> int:
            return len(self.buttons)

        def nth(self, index: int) -> _Button:
            return self.buttons[index]

    class _Modal:
        def __init__(self, *, text: str, confirm_button: _Button) -> None:
            self.text = text
            self.confirm_button = confirm_button

        def is_visible(self) -> bool:
            return True

        def inner_text(self) -> str:
            return self.text

        def locator(self, selector: str) -> _ButtonSet:
            if selector == "[ng-click='confirm()']":
                if self.confirm_button.ng_click == "confirm()":
                    return _ButtonSet([self.confirm_button])
                return _ButtonSet([])
            if selector in ("button", "a", "input[type='button']"):
                return _ButtonSet([self.confirm_button])
            raise AssertionError(selector)

    class _ModalSet:
        def __init__(self, modals: list[_Modal]) -> None:
            self.modals = modals

        def count(self) -> int:
            return len(self.modals)

        def nth(self, index: int) -> _Modal:
            return self.modals[index]

    class _Page:
        def __init__(self, modal: _Modal) -> None:
            self.modal = modal
            self.waited_ms: int | None = None

        def locator(self, selector: str) -> _ModalSet:
            if selector == ".queue-modal-window":
                return _ModalSet([self.modal])
            if selector in (".modal-dialog", ".modal", "[role='dialog']"):
                return _ModalSet([])
            raise AssertionError(selector)

        def wait_for_timeout(self, value: int) -> None:
            self.waited_ms = value

    confirm_button = _Button(label="确认", ng_click="confirm()")
    modal = _Modal(
        text="极速出单系统 该账号已登陆，是否注销并从当前设备重新登陆？ 取消 确认",
        confirm_button=confirm_button,
    )
    page = _Page(modal)

    result = _handle_shared_account_modal(page)

    assert result is not None
    assert result["confirm_button_label"] == "确认"
    assert "该账号已登陆" in str(result["modal_message"])
    assert confirm_button.clicked is True
    assert page.waited_ms == 1200
