from __future__ import annotations

import base64
import json
import re
import traceback
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from PIL import Image, ImageChops, ImageDraw, ImageFont
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, Playwright, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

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


BPIC_ACCEPTED_VEHICLE_MATERIALS = ("vehicle_license", "vehicle_certificate")
HK_TZ = timezone(timedelta(hours=8))
AUTH_ARTIFACT_TOKENS = ("auth", "token", "session", "login", "ticket", "sso", "jwt", "sid", "user")
BPIC_CALCULATION_DUPLICATE_TOKENS = ("重复", "已投保", "已出单", "已承保", "已有保单", "已有报价单")
BPIC_PREMIUM_BREAKDOWN_LABELS = ("交强险保费", "商业险保费", "车船税", "非车险保费", "总保费", "总金额")
BPIC_PAYMENT_QR_HINT_TOKENS = ("微信扫一扫", "二维码支付", "支付二维码", "交费流水号", "缴费流水号")
BPIC_SUBMISSION_PENDING_TOKENS = ("核保中", "提交中", "处理中", "请稍候", "请等待")
SHARED_ACCOUNT_MODAL_TOKENS = (
    "该账号已登陆",
    "该账号已登录",
    "重新登陆",
    "重新登录",
    "其他机器登录",
    "是否继续",
    "是否注销并从当前设备重新登陆",
    "是否注销并从当前设备重新登录",
)
SHARED_ACCOUNT_CONFIRM_TOKENS = ("确认", "继续", "继续登录", "重新登录", "重新登陆")
BPIC_FIELD_CATALOG_SCENARIOS = (
    "default",
    "motorcycle_personal_agent",
)
BPIC_MOTORCYCLE_TEST_DEFAULTS = {
    "policy_province": "湖南省",
    "department_name": "43100004--湖南郴州中心支公司直销业务二部",
    "agent_name": "陈永辉",
    "handler_name": "王艳",
    "postal_code": "423000",
    "policy_city": "郴州市",
    "policy_county": "北湖区",
}
BPIC_VEHICLE_IDENTITY_FIELD_CONFIG = {
    "vin": {
        "label": "车架号",
        "selector": "input[ng-model='proposal.insuredObject.policyCar.VIN']",
        "required": True,
    },
    "engine_number": {
        "label": "发动机号",
        "selector": "input[ng-model='proposal.insuredObject.policyCar.engine']",
        "required": True,
    },
    "plate_number": {
        "label": "号牌号码",
        "selector": "#inputPlateNo",
        "required": False,
    },
}


def _normalized_text(value: str | None) -> str:
    return " ".join(str(value or "").split()).strip()


def _choice_match_key(value: str | None) -> str:
    normalized = _normalized_text(value)
    return "".join(ch for ch in normalized if ch not in "\"'“”‘’")


def _to_positive_int(value: Any, *, default: int | None = None) -> int | None:
    try:
        resolved = int(value)
    except (TypeError, ValueError):
        return default
    if resolved <= 0:
        return default
    return resolved


def _normalize_bpic_vehicle_identity_value(field_name: str, value: str | None) -> str:
    normalized = str(value or "").strip().upper()
    if not normalized:
        return ""
    normalized = (
        normalized.replace("\u00a0", "")
        .replace("\u3000", "")
        .replace(" ", "")
        .replace("-", "")
        .replace("－", "")
        .replace("_", "")
        .replace("/", "")
        .replace("\\", "")
        .replace("·", "")
        .replace(".", "")
    )
    if field_name == "plate_number":
        normalized = normalized.replace("•", "").replace("•", "")
    return normalized


def _load_bpic_accident_product_catalog(path: Path, *, fallback_default_amount: int) -> dict[str, Any]:
    fallback_amount = _to_positive_int(fallback_default_amount, default=200) or 200
    catalog: dict[str, Any] = {
        "default_amount": fallback_amount,
        "packages": [],
        "source_path": str(path),
        "loaded": False,
    }
    if not path.exists():
        return catalog

    try:
        raw_payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return catalog
    if not isinstance(raw_payload, dict):
        return catalog

    default_amount = _to_positive_int(raw_payload.get("default_amount"), default=fallback_amount) or fallback_amount
    packages: list[dict[str, Any]] = []
    for item in raw_payload.get("packages", []):
        if not isinstance(item, dict):
            continue
        amount = _to_positive_int(item.get("amount"))
        if amount is None:
            continue
        packages.append(
            {
                "amount": amount,
                "enabled": bool(item.get("enabled", True)),
                "risk_type": str(item.get("risk_type") or "").strip(),
                "risk_name": str(item.get("risk_name") or "").strip(),
                "product_name": str(item.get("product_name") or "").strip(),
                "plan_name": str(item.get("plan_name") or "").strip(),
                "quantity": _to_positive_int(item.get("quantity"), default=1) or 1,
                "note": str(item.get("note") or "").strip(),
                "effective_from": str(item.get("effective_from") or "").strip(),
            }
        )
    packages.sort(key=lambda item: int(item.get("amount") or 0))
    catalog.update(
        {
            "default_amount": default_amount,
            "packages": packages,
            "loaded": True,
        }
    )
    return catalog


def _resolve_bpic_accident_package(catalog: dict[str, Any], *, requested_amount: int | None) -> dict[str, Any]:
    default_amount = _to_positive_int(catalog.get("default_amount"), default=200) or 200
    resolved_amount = _to_positive_int(requested_amount, default=default_amount) or default_amount
    packages = catalog.get("packages")
    normalized_packages = [item for item in packages if isinstance(item, dict)] if isinstance(packages, list) else []
    matched = next((item for item in normalized_packages if int(item.get("amount") or 0) == resolved_amount), None)
    available_amounts = [int(item.get("amount") or 0) for item in normalized_packages if int(item.get("amount") or 0) > 0]
    if matched is None:
        return {
            "ok": False,
            "reason": "package_not_found",
            "resolved_amount": resolved_amount,
            "package": None,
            "available_amounts": available_amounts,
        }
    if not bool(matched.get("enabled")):
        return {
            "ok": False,
            "reason": "package_disabled",
            "resolved_amount": resolved_amount,
            "package": matched,
            "available_amounts": available_amounts,
        }
    return {
        "ok": True,
        "reason": "resolved",
        "resolved_amount": resolved_amount,
        "package": matched,
        "available_amounts": available_amounts,
    }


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


def _handle_shared_account_modal(page: Page) -> dict[str, Any] | None:
    modal_selectors = (".queue-modal-window", ".modal-dialog", ".modal", "[role='dialog']")
    for selector in modal_selectors:
        try:
            modal_locator = page.locator(selector)
            modal_count = modal_locator.count()
        except PlaywrightError:
            continue
        for index in range(modal_count):
            modal = modal_locator.nth(index)
            try:
                if not modal.is_visible():
                    continue
                modal_text = modal.inner_text().strip()
            except PlaywrightError:
                continue
            if not modal_text or not any(token in modal_text for token in SHARED_ACCOUNT_MODAL_TOKENS):
                continue
            confirm_label = "确认"
            confirm_locators = (
                (modal.locator("[ng-click='confirm()']"), True),
                (modal.locator("button"), False),
                (modal.locator("a"), False),
                (modal.locator("input[type='button']"), False),
            )
            for button_locator, is_direct_confirm_action in confirm_locators:
                try:
                    button_count = button_locator.count()
                except PlaywrightError:
                    continue
                for button_index in range(button_count):
                    button = button_locator.nth(button_index)
                    try:
                        if not button.is_visible():
                            continue
                    except PlaywrightError:
                        continue
                    label: str | None = None
                    try:
                        label = button.inner_text().strip()
                    except PlaywrightError:
                        label = None
                    if not label:
                        try:
                            label = (button.get_attribute("value") or "").strip()
                        except PlaywrightError:
                            label = ""
                    if not is_direct_confirm_action and label not in SHARED_ACCOUNT_CONFIRM_TOKENS:
                        continue
                    button.click()
                    page.wait_for_timeout(1200)
                    return {
                        "modal_message": modal_text,
                        "confirm_button_label": label or confirm_label,
                        "modal_selector": selector,
                    }
    return None


def _wait_for_visible_draft_confirmation() -> None:
    print("BPIC 摩托车录单草稿已填写完成，浏览器将保持打开供人工复核。确认关闭请输入 Y。")
    while True:
        command = input("请输入 Y 后关闭浏览器并退出：").strip().lower()
        if command == "y":
            return
        print("当前仍保持浏览器打开。确认无误后请输入 Y。")


def _attach_dialog_collector(page: Page, dialogs: list[dict[str, Any]]) -> None:
    page.on(
        "dialog",
        lambda dialog: (
            dialogs.append(
                {
                    "type": dialog.type,
                    "message": dialog.message,
                    "page_url": page.url,
                }
            ),
            dialog.dismiss(),
        ),
    )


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


def _parse_bpic_labeled_amounts(
    text: str | None,
    *,
    labels: tuple[str, ...] = BPIC_PREMIUM_BREAKDOWN_LABELS,
) -> dict[str, str]:
    normalized = str(text or "").replace("\u3000", " ").replace("\xa0", " ")
    lines = [line.strip() for line in normalized.splitlines() if line.strip()]
    values: dict[str, str] = {}
    for index, line in enumerate(lines):
        for label in labels:
            if label in values or label not in line:
                continue
            candidate = line.split(label, 1)[1].strip(" ：:")
            if not candidate and index + 1 < len(lines):
                candidate = lines[index + 1].strip()
            match = re.search(r"-?\d+(?:\.\d+)?", candidate)
            if match:
                values[label] = match.group(0)
            elif candidate:
                values[label] = candidate[:60]
    return values


def _extract_bpic_order_identifiers(text: str | None) -> dict[str, Any]:
    normalized = str(text or "").replace("\xa0", " ")

    def _first(pattern: str) -> str | None:
        match = re.search(pattern, normalized, flags=re.IGNORECASE | re.MULTILINE | re.DOTALL)
        if not match:
            return None
        return str(match.group(1) or "").strip() or None

    def _all(pattern: str) -> list[str]:
        values = []
        for item in re.findall(pattern, normalized, flags=re.IGNORECASE | re.MULTILINE | re.DOTALL):
            if isinstance(item, tuple):
                value = str(item[-1] or "").strip()
            else:
                value = str(item or "").strip()
            if value and value not in values:
                values.append(value)
        return values

    proposal_no_ta_values = _all(r"驾意险[\s\S]{0,20}?投保单号[:：]?\s*([A-Za-z0-9,-]+)")
    generic_proposal_nos = _all(r"投保单号[:：]?\s*([A-Za-z0-9-]+)")

    return {
        "order_no": _first(r"订单号[:：]?\s*([A-Za-z0-9-]+)"),
        "proposal_no_ci": _first(r"交强险[\s\S]{0,20}?投保单号[:：]?\s*([A-Za-z0-9-]+)"),
        "proposal_no_bi": _first(r"商业险[\s\S]{0,20}?投保单号[:：]?\s*([A-Za-z0-9-]+)"),
        "proposal_no_di": _first(r"(?:驾意险|驾乘险|驾驶人意外险)[\s\S]{0,20}?投保单号[:：]?\s*([A-Za-z0-9-]+)"),
        "proposal_no_ta_values": proposal_no_ta_values,
        "generic_proposal_nos": generic_proposal_nos,
    }


def _timestamp_label(now: datetime | None = None) -> str:
    current = now or datetime.now(HK_TZ)
    return current.strftime("%Y%m%d-%H%M%S")


def _option_texts(page: Page, selector: str) -> list[str]:
    options: list[str] = []
    for handle in page.query_selector_all(selector):
        try:
            value = (handle.inner_text() or "").strip()
        except PlaywrightError:
            continue
        if value:
            options.append(value)
    return options


def _selected_option_text(locator: Any) -> str | None:
    try:
        selected = locator.locator("option:checked")
        if selected.count() <= 0:
            return None
        value = selected.first.inner_text().strip()
    except PlaywrightError:
        return None
    return value or None


def _select_option_by_label(page: Page, selector: str, label: str, *, wait_ms: int = 1800) -> bool:
    locator = page.locator(selector)
    if locator.count() <= 0:
        return False
    control = locator.first
    try:
        options_locator = control.locator("option")
        option_count = options_locator.count()
    except PlaywrightError:
        return False
    options: list[str] = []
    for index in range(option_count):
        try:
            value = options_locator.nth(index).inner_text().strip()
        except PlaywrightError:
            continue
        if value:
            options.append(value)
    if label not in options:
        return False
    control.select_option(label=label)
    page.wait_for_timeout(wait_ms)
    return True


def _select_first_nonempty_option(page: Page, selector: str, *, wait_ms: int = 1800) -> str | None:
    locator = page.locator(selector)
    if locator.count() <= 0:
        return None
    try:
        control = locator.first
        options = control.locator("option")
        option_count = options.count()
    except PlaywrightError:
        return None
    for index in range(option_count):
        try:
            text = options.nth(index).inner_text().strip()
        except PlaywrightError:
            continue
        if not text or text.startswith("?"):
            continue
        control.select_option(index=index)
        page.wait_for_timeout(wait_ms)
        return text
    return None


def _current_selected_option_by_selector(page: Page, selector: str) -> str | None:
    locator = page.locator(selector)
    if locator.count() <= 0:
        return None
    return _selected_option_text(locator.first)


def _select_option_by_label_with_retry(
    page: Page,
    selector: str,
    label: str,
    *,
    attempts: int = 4,
    wait_ms: int = 900,
) -> dict[str, Any]:
    locator = page.locator(selector)
    if locator.count() <= 0:
        return {"ok": False, "reason": "control_not_found", "options": []}
    control = locator.first
    target_key = _choice_match_key(label)
    last_options: list[str] = []
    for _ in range(max(attempts, 1)):
        try:
            control.click(force=True)
        except PlaywrightError:
            pass
        page.wait_for_timeout(wait_ms)
        try:
            options_locator = control.locator("option")
            option_count = options_locator.count()
        except PlaywrightError:
            option_count = 0
        options: list[str] = []
        for index in range(option_count):
            try:
                value = options_locator.nth(index).inner_text().strip()
            except PlaywrightError:
                continue
            if value:
                options.append(value)
        last_options = options
        matched_option = next((option for option in options if _choice_match_key(option) == target_key), None)
        if matched_option is None:
            continue
        try:
            control.select_option(label=matched_option)
        except PlaywrightError as exc:
            return {"ok": False, "reason": "select_failed", "detail": str(exc), "options": options}
        page.wait_for_timeout(wait_ms)
        return {"ok": True, "reason": "selected", "options": options, "matched_option": matched_option}
    return {"ok": False, "reason": "option_not_found", "options": last_options}


def _apply_accident_product_selection_by_scope(
    page: Page,
    *,
    risk_type: str,
    risk_name: str,
    product_name: str,
    plan_name: str,
    quantity: str,
) -> dict[str, Any]:
    try:
        result = page.evaluate(
            """
            (args) => {
              const finish = (payload) => JSON.stringify(payload);
              const riskType = args && args.riskType ? args.riskType : '';
              const riskName = args && args.riskName ? args.riskName : '';
              const productName = args && args.productName ? args.productName : '';
              const planName = args && args.planName ? args.planName : '';
              const quantity = args && args.quantity ? args.quantity : '';
              const normalize = (value) => String(value ?? '').replace(/\\s+/g, ' ').trim();
              try {
                if (!window.angular) {
                  return finish({ ok: false, reason: 'missing_angular' });
                }
                const selectEl = document.querySelector("select[ng-model='product.classCode']");
                if (!selectEl) {
                  return finish({ ok: false, reason: 'product_row_not_found' });
                }
                const rowScope = window.angular.element(selectEl).scope();
                const injector = window.angular.element(document.body).injector();
                const root = injector ? injector.get('$rootScope') : null;
                if (!rowScope || !rowScope.product) {
                  return finish({ ok: false, reason: 'product_scope_not_found' });
                }
                const product = rowScope.product;
                const afterChange = () => {
                  if (typeof rowScope.cleanAllTarget === 'function') {
                    rowScope.cleanAllTarget('querySequenceNo');
                  }
                  if (typeof rowScope.clearTAUUID === 'function') {
                    rowScope.clearTAUUID();
                  }
                  if (root && !root.$$phase) {
                    root.$apply();
                  }
                };
                const matchInList = (items, predicate, text) => {
                  const target = normalize(text);
                  if (!Array.isArray(items) || !target) {
                    return null;
                  }
                  return items.find((item) => predicate(item).some((candidate) => normalize(candidate) === target)) || null;
                };
                const available = {
                  class_codes: [],
                  risk_codes: [],
                  product_keys: [],
                  combos: [],
                  perunit_list: [],
                };
                const applied = {};

                if (typeof rowScope.filterClassCode === 'function') {
                  rowScope.filterClassCode(product.num);
                  afterChange();
                }
                available.class_codes = Array.isArray(product.classCodes)
                  ? product.classCodes.map((item) => item.className || item.classCode || '')
                  : [];
                const classMatch = matchInList(product.classCodes, (item) => [item.className, item.classCode], riskType);
                if (!classMatch) {
                  return finish({ ok: false, reason: 'class_code_not_found', available, applied });
                }
                product.classCode = classMatch.classCode;
                applied.class_code = classMatch.className || classMatch.classCode || '';
                if (typeof rowScope.changeClassCode === 'function') {
                  rowScope.changeClassCode(product.classCode, product.num);
                }
                afterChange();

                available.risk_codes = Array.isArray(product.riskCodes)
                  ? product.riskCodes.map((item) => item.riskName || item.riskCode || '')
                  : [];
                const riskMatch = matchInList(product.riskCodes, (item) => [item.riskName, item.riskCode], riskName);
                if (!riskMatch) {
                  return finish({ ok: false, reason: 'risk_code_not_found', available, applied });
                }
                product.riskCode = riskMatch.riskCode;
                applied.risk_code = riskMatch.riskName || riskMatch.riskCode || '';
                if (typeof rowScope.changeProductsRiskCode === 'function') {
                  rowScope.changeProductsRiskCode(product.riskCode, product.num);
                }
                afterChange();

                available.product_keys = Array.isArray(product.productKeysTemp)
                  ? product.productKeysTemp.map((item) => item.productCName || item.productKey || '')
                  : [];
                const productMatch = matchInList(product.productKeysTemp, (item) => [item.productCName, item.productKey], productName);
                if (!productMatch) {
                  return finish({ ok: false, reason: 'product_key_not_found', available, applied });
                }
                product.productKey = productMatch.productKey;
                applied.product_key = productMatch.productCName || productMatch.productKey || '';
                if (typeof rowScope.changeProduct === 'function') {
                  rowScope.changeProduct(product.productKey, product.num);
                }
                afterChange();

                available.combos = Array.isArray(product.combos)
                  ? product.combos.map((item) => item.comboName || item.comboCode || '')
                  : [];
                const comboMatch = matchInList(product.combos, (item) => [item.comboName, item.comboCode], planName);
                if (!comboMatch) {
                  return finish({ ok: false, reason: 'combo_not_found', available, applied });
                }
                product.comboCode = comboMatch.comboCode;
                applied.combo_code = comboMatch.comboName || comboMatch.comboCode || '';
                if (typeof rowScope.changeCombo === 'function') {
                  rowScope.changeCombo(product.comboCode, product.num);
                }
                afterChange();

                available.perunit_list = Array.isArray(product.perunitList)
                  ? product.perunitList.map((item) => String(item))
                  : [];
                const quantityMatch = Array.isArray(product.perunitList)
                  ? product.perunitList.find((item) => normalize(item) === normalize(quantity))
                  : null;
                if (quantityMatch === undefined || quantityMatch === null) {
                  return finish({ ok: false, reason: 'perunit_not_found', available, applied });
                }
                product.perunit = quantityMatch;
                applied.perunit = String(quantityMatch);
                if (typeof rowScope.changePerunit === 'function') {
                  rowScope.changePerunit(product.perunit);
                }
                afterChange();

                return finish({ ok: true, available, applied });
              } catch (error) {
                return finish({
                  ok: false,
                  reason: 'script_error',
                  detail: String(error && error.message ? error.message : error),
                });
              }
            }
            """,
            {
                "riskType": risk_type,
                "riskName": risk_name,
                "productName": product_name,
                "planName": plan_name,
                "quantity": quantity,
            },
        )
    except PlaywrightError as exc:
        return {"ok": False, "reason": "scope_apply_failed", "detail": str(exc)}
    if isinstance(result, str):
        try:
            payload = json.loads(result)
        except json.JSONDecodeError:
            return {"ok": False, "reason": "invalid_scope_result", "detail": result}
        return payload if isinstance(payload, dict) else {"ok": False, "reason": "invalid_scope_result", "detail": payload}
    return result if isinstance(result, dict) else {"ok": False, "reason": "invalid_scope_result"}


def _set_checkbox_state(page: Page, selector: str, *, checked: bool, wait_ms: int = 800) -> bool:
    locator = page.locator(selector)
    if locator.count() <= 0:
        return False
    try:
        current = locator.first.is_checked()
    except PlaywrightError:
        return False
    if current == checked:
        return True
    try:
        if checked:
            locator.first.check(force=True)
        else:
            locator.first.uncheck(force=True)
    except PlaywrightError:
        try:
            result = locator.first.evaluate(
                """
                (el, nextChecked) => {
                  el.checked = nextChecked;
                  const modelPath = el.getAttribute('ng-model') || '';
                  if (window.angular) {
                    const ngElement = window.angular.element(el);
                    const scope = ngElement.scope() || ngElement.isolateScope();
                    const injector = window.angular.element(document.body).injector();
                    const root = injector ? injector.get('$rootScope') : null;
                    const assignModelValue = (targetScope) => {
                      if (!targetScope || !modelPath) return;
                      const segments = modelPath.split('.');
                      let cursor = targetScope;
                      for (let index = 0; index < segments.length - 1; index += 1) {
                        const segment = segments[index];
                        if (cursor && typeof cursor === 'object' && segment in cursor) {
                          cursor = cursor[segment];
                        } else {
                          cursor = null;
                          break;
                        }
                      }
                      if (cursor && typeof cursor === 'object') {
                        cursor[segments[segments.length - 1]] = nextChecked;
                      }
                    };
                    assignModelValue(scope);
                    if (scope && modelPath === 'products.insureTA') {
                      if (typeof scope.showProductList === 'function') {
                        scope.showProductList();
                      }
                      if (typeof scope.cleanAllTarget === 'function') {
                        scope.cleanAllTarget('querySequenceNo');
                      }
                      if (typeof scope.clearTAUUID === 'function') {
                        scope.clearTAUUID();
                      }
                    }
                    if (root && !root.$$phase) {
                      root.$apply();
                    }
                  }
                  el.dispatchEvent(new Event('input', { bubbles: true }));
                  el.dispatchEvent(new Event('change', { bubbles: true }));
                  return { checked: !!el.checked };
                }
                """,
                checked,
            )
            if not isinstance(result, dict) or bool(result.get("checked")) != checked:
                return False
        except PlaywrightError:
            return False
    page.wait_for_timeout(wait_ms)
    return True


def _set_input_value(page: Page, selector: str, value: str, *, wait_ms: int = 700) -> bool:
    locator = page.locator(selector)
    if locator.count() <= 0:
        return False
    try:
        locator.first.scroll_into_view_if_needed()
    except PlaywrightError:
        pass
    try:
        locator.first.fill(value)
    except PlaywrightError:
        try:
            locator.first.click(force=True)
            locator.first.fill(value)
        except PlaywrightError:
            try:
                locator.first.evaluate(
                    """
                    (el, nextValue) => {
                      el.value = nextValue;
                      el.dispatchEvent(new Event('input', { bubbles: true }));
                      el.dispatchEvent(new Event('change', { bubbles: true }));
                      el.dispatchEvent(new Event('blur', { bubbles: true }));
                    }
                    """,
                    value,
                )
            except PlaywrightError:
                return False
    try:
        locator.first.blur()
    except PlaywrightError:
        page.keyboard.press("Tab")
    page.wait_for_timeout(wait_ms)
    return True


def _sync_bpic_tax_models(page: Page, *, wait_ms: int = 1800) -> dict[str, Any]:
    script = """
    (async () => {
      if (!window.angular) {
        return { ok: false, reason: 'missing_angular' };
      }
      const scope = window.angular.element(document.querySelector("ng-form[name='formProposal']") || document.body).scope();
      const injector = window.angular.element(document.body).injector();
      if (!scope || !injector) {
        return { ok: false, reason: 'missing_scope_or_injector' };
      }
      const root = injector.get('$rootScope');
      const proposal = scope.proposal || {};
      const customer = proposal.customer || {};
      const insuredObject = proposal.insuredObject || {};
      const policyCar = insuredObject.policyCar || {};
      const simpleCar = insuredObject.simpleStadarCar || {};
      const CI = scope.CI || {};
      const tax = CI.tax || {};
      const insured = customer.insured || {};
      const policyHolder = customer.policyHolder || {};
      const applyDigest = () => {
        if (!root.$$phase) {
          root.$apply();
        }
      };
      const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
      const plateNo = policyCar.plateNo || '';
      const plateType = policyCar.plateType || '';
      const licenseCategory = policyCar.licenseCategory || '';
      const unladenMass = simpleCar.unladenMass || '';
      const taxPayerIdentificationCode = insured.identifyNumber || policyHolder.identifyNumber || '';
      const taxPayerIdentifyNumber = insured.identifyNumber || policyHolder.identifyNumber || '';
      const taxPayerName = insured.name || policyHolder.name || '';

      if (taxPayerIdentificationCode && !tax.taxPayerIdentificationCode) {
        tax.taxPayerIdentificationCode = taxPayerIdentificationCode;
      }
      if (taxPayerIdentifyNumber && !tax.taxPayerIdentifyNumber) {
        tax.taxPayerIdentifyNumber = taxPayerIdentifyNumber;
      }
      if (taxPayerName && !tax.taxPayerName) {
        tax.taxPayerName = taxPayerName;
      }
      if (licenseCategory && !tax.licenseCategory) {
        tax.licenseCategory = licenseCategory;
      }
      if (typeof scope.setTaxInfo === 'function') {
        try {
          scope.setTaxInfo(plateNo, plateType);
        } catch (error) {
          // Ignore site-side tax sync errors and continue with model sync fallback.
        }
      }
      applyDigest();
      await pause(500);
      if (typeof scope.verificationTax === 'function') {
        try {
          scope.verificationTax(proposal);
        } catch (error) {
          // verificationTax is best-effort in draft mode.
        }
      }
      applyDigest();
      await pause(500);
      if (unladenMass && !tax.unladenMass) {
        tax.unladenMass = unladenMass;
      }
      if (unladenMass && typeof scope.calculateTaxUnit === 'function') {
        try {
          scope.calculateTaxUnit(unladenMass);
        } catch (error) {
          // Some product branches skip this helper; keep the direct model sync.
        }
      }
      if (typeof scope.setUnladenMassCSBJ === 'function') {
        try {
          scope.setUnladenMassCSBJ();
        } catch (error) {
          // Not every product flow exposes this helper.
        }
      }
      applyDigest();
      await pause(500);

      const invalidCoverageFields = Array.from(
        document.querySelectorAll("ng-form[name='formCoverage'] .ng-invalid-required")
      ).map((el) => ({
        tag: el.tagName.toLowerCase(),
        name: el.getAttribute('name') || '',
        ng_model: el.getAttribute('ng-model') || '',
        value: typeof el.value === 'string' ? el.value : '',
      }));

      return {
        ok: true,
        tax_unladen_mass: tax.unladenMass || '',
        vehicle_unladen_mass: simpleCar.unladenMass || '',
        tax_license_category: tax.licenseCategory || '',
        tax_payer_identification_code: tax.taxPayerIdentificationCode || '',
        tax_payer_identify_number: tax.taxPayerIdentifyNumber || '',
        tax_payer_name: tax.taxPayerName || '',
        invalid_coverage_fields: invalidCoverageFields,
      };
    })()
    """
    try:
        raw_result = page.evaluate(f"(async () => JSON.stringify(await {script}))()")
    except PlaywrightError as exc:
        return {"ok": False, "reason": "tax_sync_failed", "detail": str(exc)}
    try:
        result = json.loads(raw_result) if isinstance(raw_result, str) and raw_result else {}
    except json.JSONDecodeError:
        result = {}
    page.wait_for_timeout(wait_ms)
    if isinstance(result, dict):
        return result
    return {"ok": False, "reason": "empty_result"}


def _click_radio_by_value(page: Page, selector: str, value: str, *, wait_ms: int = 700) -> bool:
    locator = page.locator(f"{selector}[value='{value}']")
    if locator.count() <= 0:
        return False
    locator.first.check(force=True)
    page.wait_for_timeout(wait_ms)
    return True


def _select_typeahead_value(
    page: Page,
    *,
    input_selector: str,
    value: str,
    wait_ms: int = 1800,
    remove_readonly: bool = False,
) -> dict[str, Any]:
    locator = page.locator(input_selector)
    if locator.count() <= 0:
        return {"ok": False, "reason": "missing_input"}

    if remove_readonly:
        try:
            locator.first.evaluate("(el) => el.removeAttribute('readonly')")
        except PlaywrightError:
            return {"ok": False, "reason": "readonly_override_failed"}

    try:
        locator.first.click()
        locator.first.fill("")
        locator.first.fill(value)
    except PlaywrightError as exc:
        return {"ok": False, "reason": "fill_failed", "detail": str(exc)}

    page.wait_for_timeout(1200)

    suggestion_clicked = False
    suggestion_text: str | None = None
    suggestion_list_id = locator.first.get_attribute("aria-owns")
    if suggestion_list_id:
        suggestions = page.locator(f"#{suggestion_list_id} li")
        try:
            suggestion_count = suggestions.count()
        except PlaywrightError:
            suggestion_count = 0
        normalized_target = value.strip()
        for index in range(suggestion_count):
            candidate = suggestions.nth(index)
            try:
                text = candidate.inner_text().strip()
            except PlaywrightError:
                continue
            if normalized_target and normalized_target not in text:
                continue
            try:
                candidate.click()
            except PlaywrightError:
                continue
            suggestion_clicked = True
            suggestion_text = text
            break

    if not suggestion_clicked:
        try:
            locator.first.press("ArrowDown")
            locator.first.press("Enter")
            suggestion_clicked = True
        except PlaywrightError:
            return {"ok": False, "reason": "no_suggestion_selected"}

    page.wait_for_timeout(wait_ms)
    return {
        "ok": True,
        "selected": _locator_input_value(page, input_selector),
        "suggestion_text": suggestion_text,
    }


def _ensure_typeahead_value(
    page: Page,
    *,
    input_selector: str,
    value: str,
    wait_ms: int = 1800,
    remove_readonly: bool = False,
) -> dict[str, Any]:
    expected = str(value or "").strip()
    if not expected:
        return {"ok": False, "reason": "empty_value"}
    current = _locator_input_value(page, input_selector)
    if _choice_match_key(current) == _choice_match_key(expected) and str(current or "").strip():
        return {
            "ok": True,
            "reason": "already_selected",
            "selected": current,
            "suggestion_text": None,
        }
    result = _select_typeahead_value(
        page,
        input_selector=input_selector,
        value=expected,
        wait_ms=wait_ms,
        remove_readonly=remove_readonly,
    )
    selected = _locator_input_value(page, input_selector)
    if _choice_match_key(selected) == _choice_match_key(expected):
        result["ok"] = True
        result["selected"] = selected
        return result
    result["ok"] = False
    result["selected"] = selected
    result["reason"] = "value_mismatch_after_select"
    return result


def _wait_for_bpic_save_page(page: Page, *, timeout_ms: int = 12000) -> dict[str, Any]:
    save_button = page.locator("button[ng-click='save()']")
    try:
        if save_button.count() <= 0:
            return {"ok": False, "reason": "save_button_not_found"}
        save_button.first.wait_for(state="visible", timeout=timeout_ms)
    except PlaywrightError as exc:
        return {"ok": False, "reason": "save_page_not_ready", "detail": str(exc)}
    page.wait_for_timeout(1200)
    return {
        "ok": True,
        "reason": "save_page_ready",
        "title": page.title(),
        "page_url": page.url,
    }


def _wait_for_bpic_saveall_page(page: Page, *, timeout_ms: int = 12000) -> dict[str, Any]:
    try:
        page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    except PlaywrightError:
        pass
    form_locator = page.locator("form[name='frm']")
    save_button = page.locator("#subb")
    province_select = page.locator("#addrprovince")
    try:
        if form_locator.count() <= 0:
            return {"ok": False, "reason": "saveall_form_not_found"}
        if save_button.count() <= 0:
            return {"ok": False, "reason": "saveall_submit_not_found"}
        if province_select.count() <= 0:
            return {"ok": False, "reason": "saveall_province_not_found"}
        save_button.first.wait_for(state="visible", timeout=timeout_ms)
    except PlaywrightError as exc:
        return {"ok": False, "reason": "saveall_page_not_ready", "detail": str(exc)}
    page.wait_for_timeout(1200)
    form_action = None
    try:
        form_action = form_locator.first.get_attribute("action")
    except PlaywrightError:
        form_action = None
    return {
        "ok": True,
        "reason": "saveall_page_ready",
        "title": page.title(),
        "page_url": page.url,
        "form_action": form_action,
    }


def _open_bpic_accident_save_page(
    page: Page,
    *,
    dialogs: list[dict[str, Any]],
    timeout_ms: int = 15000,
) -> tuple[Page, dict[str, Any]]:
    confirm_button = page.locator("button[ng-click*='confirmTA']").first
    try:
        with page.context.expect_page(timeout=timeout_ms) as popup_info:
            confirm_button.click()
        save_page = popup_info.value
        _attach_dialog_collector(save_page, dialogs)
        try:
            save_page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
        except PlaywrightError:
            pass
        save_page.wait_for_timeout(1800)
        try:
            save_page.bring_to_front()
        except PlaywrightError:
            pass
        return save_page, {
            "ok": True,
            "reason": "popup_opened",
            "opened_new_page": True,
            "page_url": save_page.url,
            "page_title": save_page.title(),
        }
    except PlaywrightTimeoutError:
        try:
            confirm_button.click()
            page.wait_for_timeout(1800)
        except PlaywrightError as exc:
            return page, {
                "ok": False,
                "reason": "confirm_click_failed",
                "detail": str(exc),
                "opened_new_page": False,
            }
        return page, {
            "ok": True,
            "reason": "popup_not_detected",
            "opened_new_page": False,
            "page_url": page.url,
            "page_title": page.title(),
        }


def _wait_for_select_option_label(
    page: Page,
    selector: str,
    label: str,
    *,
    timeout_ms: int = 12000,
    poll_ms: int = 500,
) -> dict[str, Any]:
    normalized_target = _choice_match_key(label)
    deadline = time.time() + (timeout_ms / 1000.0)
    last_options: list[str] = []
    while time.time() < deadline:
        locator = page.locator(selector)
        if locator.count() > 0:
            try:
                options_locator = locator.first.locator("option")
                option_count = options_locator.count()
            except PlaywrightError:
                option_count = 0
            options: list[str] = []
            for index in range(option_count):
                try:
                    option_text = options_locator.nth(index).inner_text().strip()
                except PlaywrightError:
                    continue
                if option_text:
                    options.append(option_text)
            last_options = options
            if any(_choice_match_key(option) == normalized_target for option in options):
                return {
                    "ok": True,
                    "reason": "option_available",
                    "options": options,
                }
        page.wait_for_timeout(poll_ms)
    return {
        "ok": False,
        "reason": "option_not_available",
        "options": last_options,
    }


def _capture_bpic_submit_modal_state(page: Page) -> dict[str, Any]:
    script = """
    (() => {
      const bodyText = document.body && document.body.innerText ? document.body.innerText : '';
      const orderMatch = bodyText.match(/订单号[:：]\\s*([^\\s]+)/);
      let submitFlag = '';
      let submitDisplayMode = '';
      if (window.angular) {
        const scope = window.angular.element(document.body).scope();
        submitFlag = scope?.submitFlag || '';
        submitDisplayMode = scope?.submitDisplayMode || '';
      }
      const confirmButton = document.querySelector("button[ng-click='ok()']");
      const visible = !!(confirmButton && confirmButton.offsetParent !== null);
      return {
        submit_flag: submitFlag,
        submit_display_mode: submitDisplayMode,
        order_no: orderMatch ? orderMatch[1] : '',
        confirm_button_visible: visible,
        body_has_order_label: bodyText.indexOf('订单号') >= 0,
        body_has_success_label: bodyText.indexOf('暂存') >= 0 && bodyText.indexOf('确认') >= 0,
      };
    })()
    """
    try:
        raw_result = page.evaluate(f"JSON.stringify({script})")
    except PlaywrightError:
        return {}
    if not isinstance(raw_result, str) or not raw_result:
        return {}
    try:
        result = json.loads(raw_result)
    except json.JSONDecodeError:
        return {}
    return result if isinstance(result, dict) else {}


def _capture_bpic_visible_modal_text(page: Page) -> str:
    modal_selectors = (".queue-modal-window", ".modal-dialog", ".modal", "[role='dialog']")
    for selector in modal_selectors:
        locator = page.locator(selector)
        try:
            count = locator.count()
        except PlaywrightError:
            continue
        for index in range(count):
            candidate = locator.nth(index)
            try:
                if not candidate.is_visible():
                    continue
                text = candidate.inner_text().strip()
            except PlaywrightError:
                continue
            if text:
                return text[:2000]
    return ""


def _wait_for_bpic_save_success(
    page: Page,
    *,
    dialogs: list[dict[str, Any]],
    dialog_start_index: int,
    timeout_ms: int = 12000,
) -> dict[str, Any]:
    deadline = time.time() + (timeout_ms / 1000.0)
    while time.time() < deadline:
        new_dialogs = dialogs[dialog_start_index:]
        for dialog in new_dialogs:
            message = str(dialog.get("message") or "").strip()
            if "暂存成功" in message:
                return {
                    "ok": True,
                    "reason": "dialog_success",
                    "message": message,
                }
        try:
            body_text = page.locator("body").inner_text(timeout=1500)
        except PlaywrightError:
            body_text = ""
        if "非车信息暂存成功" in body_text or ("存储结果" in body_text and "暂存成功" in body_text):
            return {
                "ok": True,
                "reason": "saveall_result_success",
                "message": "非车信息暂存成功",
            }
        if "暂存成功" in body_text:
            return {
                "ok": True,
                "reason": "body_text_success",
                "message": "暂存成功",
            }
        modal_state = _capture_bpic_submit_modal_state(page)
        if (
            str(modal_state.get("submit_flag") or "") == "save"
            and str(modal_state.get("submit_display_mode") or "") in {"SUCCESS", "JustASUCCESS"}
        ):
            return {
                "ok": True,
                "reason": "submit_modal_success",
                "message": "暂存成功",
                "modal_state": modal_state,
            }
        if bool(modal_state.get("confirm_button_visible")) and str(modal_state.get("order_no") or "").strip():
            return {
                "ok": True,
                "reason": "submit_modal_order_success",
                "message": "暂存成功",
                "modal_state": modal_state,
            }
        page.wait_for_timeout(800)
    return {
        "ok": False,
        "reason": "save_success_not_detected",
        "dialogs": dialogs[dialog_start_index:],
        "page_text_sample": _page_text_sample(page, limit=1000),
        "modal_state": _capture_bpic_submit_modal_state(page),
    }


def _parse_bpic_lookup_value(value: str) -> tuple[str | None, str]:
    normalized = " ".join(str(value or "").split()).strip()
    if not normalized:
        return None, ""
    if "--" in normalized:
        code, name = normalized.split("--", 1)
        code = code.strip() or None
        name = name.strip()
        return code, name
    if "-" in normalized:
        code, name = normalized.split("-", 1)
        code = code.strip() or None
        name = name.strip()
        return code, name
    return None, normalized


def _matches_bpic_lookup_text(candidate_text: str, *, code: str | None, name: str) -> bool:
    normalized = " ".join(str(candidate_text or "").split()).strip()
    if not normalized:
        return False
    normalized_code = (code or "").strip()
    normalized_name = name.strip()
    normalized_variants = {
        normalized,
        normalized.replace("--", "-"),
    }
    if normalized_name and any(normalized_name in item for item in normalized_variants):
        return True
    targets = {normalized_name}
    if normalized_code:
        targets.add(normalized_code)
        targets.add(f"{normalized_code}--{normalized_name}")
        targets.add(f"{normalized_code}-{normalized_name}")
    return any(target and target in normalized_variants for target in targets)


def _select_bpic_lookup_candidate(
    items: list[dict[str, Any]],
    *,
    requested_value: str,
    code_key: str,
    name_key: str,
    fallback_first: bool = False,
) -> dict[str, Any] | None:
    request_code, request_name = _parse_bpic_lookup_value(requested_value)
    best_item: dict[str, Any] | None = None
    best_score = 0
    for item in items:
        candidate_code = str(item.get(code_key) or "").strip()
        candidate_name = str(item.get(name_key) or "").strip()
        score = 0
        if request_name and candidate_name == request_name:
            score += 10
        elif request_name and request_name in candidate_name:
            score += 6
        if request_code and candidate_code == request_code:
            score += 10
        elif request_code and request_code in candidate_code:
            score += 6
        if not request_code and request_name and candidate_name:
            score += 1
        if score > best_score:
            best_score = score
            best_item = item
    if best_item is not None and best_score > 0:
        selected = dict(best_item)
        selected["_match_mode"] = "requested"
        return selected
    if fallback_first and items:
        selected = dict(items[0])
        selected["_match_mode"] = "first_available"
        return selected
    return None


def _choose_identify_detail_candidate(
    detail_candidates: list[dict[str, Any]],
    *,
    preferred_code: str | None,
) -> dict[str, Any] | None:
    normalized_preferred = str(preferred_code or "").strip()
    if normalized_preferred:
        for candidate in detail_candidates:
            if str(candidate.get("detail_code") or "").strip() == normalized_preferred and int(candidate.get("info_count") or 0) > 0:
                return candidate
    for candidate in detail_candidates:
        if int(candidate.get("info_count") or 0) > 0:
            return candidate
    return None


def _apply_bpic_identify_zx_selection(
    page: Page,
    *,
    wait_ms: int = 1800,
) -> dict[str, Any]:
    script = """
    (async () => {
      if (!window.angular) {
        return { ok: false, reason: 'missing_angular' };
      }
      const scope = window.angular.element(document.querySelector('#identifyDetail') || document.body).scope();
      const injector = window.angular.element(document.body).injector();
      if (!scope || !injector) {
        return { ok: false, reason: 'missing_scope_or_injector' };
      }
      const root = injector.get('$rootScope');
      scope.proposal.saleInfo.identifyType = '006';
      if (typeof scope.changeIdentifyType === 'function') {
        scope.changeIdentifyType(scope.proposal.saleInfo.identifyType);
      }
      if (!root.$$phase) {
        root.$apply();
      }
      await new Promise((resolve) => setTimeout(resolve, 1000));
      const selectedDetail = scope.proposal?.saleInfo?.identifyDetail || '';
      const selectedBusinessAttribute = scope.proposal?.saleInfo?.businessAttribute || '';
      const identifyDetailText = document.querySelector("select[ng-model='proposal.saleInfo.identifyDetail']")?.selectedOptions?.[0]?.textContent?.trim() || '';
      const businessAttributeText = document.querySelector("select[ng-model='proposal.saleInfo.businessAttribute']")?.selectedOptions?.[0]?.textContent?.trim() || '';
      return {
        ok: true,
        identify_type: scope.proposal?.saleInfo?.identifyType || '',
        identify_detail: selectedDetail,
        identify_detail_text: identifyDetailText,
        identify_info: scope.proposal?.saleInfo?.identifyInfo || '',
        identify_info_visible: !!document.querySelector("select[ng-model='proposal.saleInfo.identifyInfo']"),
        business_attribute: selectedBusinessAttribute,
        business_attribute_text: businessAttributeText,
      };
    })()
    """
    try:
        raw_result = page.evaluate(f"(async () => JSON.stringify(await {script}))()")
    except PlaywrightError as exc:
        return {"ok": False, "reason": "identify_zx_failed", "detail": str(exc)}
    try:
        result = json.loads(raw_result) if isinstance(raw_result, str) and raw_result else {}
    except json.JSONDecodeError:
        result = {}
    page.wait_for_timeout(wait_ms)
    if isinstance(result, dict):
        return result
    return {"ok": False, "reason": "empty_result"}


def _apply_bpic_button_lookup_selection(
    page: Page,
    *,
    value: str,
    kind: str,
    wait_ms: int = 1800,
) -> dict[str, Any]:
    payload = json.dumps({"value": value, "kind": kind}, ensure_ascii=False)
    script = """
    (async () => {
      const { value, kind } = __PAYLOAD__;
      if (!window.angular) {
        return { ok: false, reason: 'missing_angular' };
      }
      const el = document.querySelector('#comName')
        || document.querySelector("input[ng-model='infoToView.agentName']")
        || document.querySelector('#handlerName')
        || document.body;
      const scope = window.angular.element(el).scope();
      const injector = window.angular.element(document.body).injector();
      if (!scope || !injector) {
        return { ok: false, reason: 'missing_scope_or_injector' };
      }
      const root = injector.get('$rootScope');
      const ownerScope = (prop) => {
        let current = scope;
        while (current) {
          if (Object.prototype.hasOwnProperty.call(current, prop)) {
            return current;
          }
          current = current.$parent;
        }
        return scope;
      };
      const setScopeValue = (prop, value) => {
        ownerScope(prop)[prop] = value;
      };
      const normalize = (input) => String(input || '').replace(/\\s+/g, ' ').trim();
      const parseCodeName = (input) => {
        const normalized = normalize(input);
        if (normalized.includes('--')) {
          const parts = normalized.split('--', 2);
          return { code: normalize(parts[0]), name: normalize(parts[1]) };
        }
        if (normalized.includes('-')) {
          const parts = normalized.split('-', 2);
          return { code: normalize(parts[0]), name: normalize(parts[1]) };
        }
        return { code: '', name: normalized };
      };
      const target = parseCodeName(value);
      const targetName = target.name;
      const targetCode = target.code;
      const candidates = [target.code, target.name, normalize(value)].filter((item, index, items) => item && items.indexOf(item) === index);

      const scoreItem = (candidateCode, candidateName) => {
        const codeValue = normalize(candidateCode);
        const nameValue = normalize(candidateName);
        let score = 0;
        if (targetName && nameValue === targetName) score += 10;
        else if (targetName && nameValue.includes(targetName)) score += 6;
        if (targetCode && codeValue === targetCode) score += 10;
        else if (targetCode && codeValue.includes(targetCode)) score += 6;
        if (!targetCode && targetName && nameValue) score += 1;
        return score;
      };

      const chooseBest = (items, codeKey, nameKey) => {
        let bestItem = null;
        let bestScore = 0;
        for (let index = 0; index < items.length; index += 1) {
          const item = items[index];
          const score = scoreItem(item[codeKey], item[nameKey]);
          if (score > bestScore) {
            bestScore = score;
            bestItem = item;
          }
        }
        return bestScore > 0 ? bestItem : null;
      };

      const closeTrees = () => {
        setScopeValue('hideTree', true);
        setScopeValue('handlerNameTree', true);
        setScopeValue('agentNameTree', true);
        setScopeValue('empNameTree', true);
        setScopeValue('underUnitNameTree', true);
        setScopeValue('carShopNameTree', true);
        setScopeValue('intermediaryAgentNameTree', true);
        setScopeValue('salesAgentTree', true);
        setScopeValue('identifyVipTree', true);
      };

      if (kind === 'department') {
        let items = [];
        for (let index = 0; index < candidates.length; index += 1) {
          items = await scope.getComInfo(candidates[index]) || [];
          if (items.length > 0) break;
        }
        const item = chooseBest(items, 'comCode', 'comName');
        if (!item || typeof scope.setOrganizationTreeNode !== 'function') {
          return { ok: false, reason: 'department_not_found' };
        }
        setScopeValue('hideTree', false);
        scope.setOrganizationTreeNode('logCom', item);
      } else if (kind === 'agent') {
        if (!scope.infoToView || !scope.infoToView.comName) {
          return { ok: false, reason: 'department_required' };
        }
        scope.filterAgent(targetCode || targetName || '', '');
        const items = scope.agentsInfoList || scope.agentsList || [];
        const item = chooseBest(items, 'agentCode', 'agentName');
        if (!item || typeof scope.setOrganizationTreeNode !== 'function') {
          return { ok: false, reason: 'agent_not_found' };
        }
        setScopeValue('agentNameTree', false);
        scope.setOrganizationTreeNode('agent', item);
        if (typeof scope.setSalesAndProfessionalNo === 'function') {
          scope.setSalesAndProfessionalNo(scope.proposal?.saleInfo?.businessCategories2);
        }
      } else if (kind === 'handler') {
        if (typeof scope.toggleTree === 'function') {
          closeTrees();
          scope.toggleTree('handlerName');
          if (!root.$$phase) {
            root.$apply();
          }
          await new Promise((resolve) => setTimeout(resolve, 1200));
        }
        if (typeof scope.setSalesAndProfessionalNo === 'function') {
          scope.setSalesAndProfessionalNo(scope.proposal?.saleInfo?.businessCategories2);
        }
        if (!root.$$phase) {
          root.$apply();
        }
        await new Promise((resolve) => setTimeout(resolve, 1500));
        let items = Array.isArray(scope.allSalesMan) ? scope.allSalesMan : [];
        const item = chooseBest(items, 'userCode', 'userName') || items[0] || null;
        if (!item || typeof scope.setOrganizationTreeNode !== 'function') {
          return { ok: false, reason: 'handler_not_found' };
        }
        setScopeValue('handlerNameTree', false);
        scope.setOrganizationTreeNode('handler', item);
      } else {
        return { ok: false, reason: 'unsupported_kind' };
      }

      closeTrees();
      if (!root.$$phase) {
        root.$apply();
      }
      return {
        ok: true,
        selected: kind === 'department'
          ? (scope.infoToView?.comName || '')
          : kind === 'agent'
            ? (scope.infoToView?.agentName || '')
            : (scope.infoToView?.handlerName || ''),
        saleInfo: {
          comCode: scope.proposal?.saleInfo?.comCode || '',
          agentCode: scope.proposal?.saleInfo?.agentCode || '',
          agreementNo: scope.proposal?.saleInfo?.agreementNo || '',
          handlerCode: scope.proposal?.saleInfo?.handlerCode || '',
          handlerPhone: scope.proposal?.saleInfo?.handlerPhone || '',
          cityCode: scope.proposal?.saleInfo?.cityCode || '',
          countyCode: scope.proposal?.saleInfo?.countyCode || '',
        },
        infoToView: {
          comName: scope.infoToView?.comName || '',
          agentName: scope.infoToView?.agentName || '',
          handlerName: scope.infoToView?.handlerName || '',
        },
      };
    })()
    """
    try:
        raw_result = page.evaluate(f"(async () => JSON.stringify(await {script.replace('__PAYLOAD__', payload)}))()")
    except PlaywrightError as exc:
        return {"ok": False, "reason": "button_lookup_failed", "detail": str(exc)}
    try:
        result = json.loads(raw_result) if isinstance(raw_result, str) and raw_result else {}
    except json.JSONDecodeError:
        result = {}
    page.wait_for_timeout(wait_ms)
    if isinstance(result, dict):
        return result
    return {"ok": False, "reason": "empty_result"}


def _query_bpic_handler_candidates(page: Page, *, wait_ms: int = 1800) -> dict[str, Any]:
    script = """
    (async () => {
      if (!window.angular) {
        return { ok: false, reason: 'missing_angular' };
      }
      const scope = window.angular.element(document.querySelector('#handlerName') || document.body).scope();
      const injector = window.angular.element(document.body).injector();
      if (!scope || !injector) {
        return { ok: false, reason: 'missing_scope_or_injector' };
      }
      const root = injector.get('$rootScope');
      const ownerScope = (prop) => {
        let current = scope;
        while (current) {
          if (Object.prototype.hasOwnProperty.call(current, prop)) {
            return current;
          }
          current = current.$parent;
        }
        return scope;
      };
      const setScopeValue = (prop, value) => {
        ownerScope(prop)[prop] = value;
      };
      const closeTrees = () => {
        setScopeValue('hideTree', true);
        setScopeValue('handlerNameTree', true);
        setScopeValue('agentNameTree', true);
        setScopeValue('empNameTree', true);
        setScopeValue('underUnitNameTree', true);
        setScopeValue('carShopNameTree', true);
        setScopeValue('intermediaryAgentNameTree', true);
        setScopeValue('salesAgentTree', true);
        setScopeValue('identifyVipTree', true);
      };
      closeTrees();
      if (typeof scope.toggleTree === 'function') {
        scope.toggleTree('handlerName');
        if (!root.$$phase) {
          root.$apply();
        }
        await new Promise((resolve) => setTimeout(resolve, 1200));
      }
      if (typeof scope.setSalesAndProfessionalNo === 'function') {
        scope.setSalesAndProfessionalNo(scope.proposal?.saleInfo?.businessCategories2);
      }
      if (!root.$$phase) {
        root.$apply();
      }
      await new Promise((resolve) => setTimeout(resolve, 1500));
      let items = Array.isArray(scope.allSalesMan) ? scope.allSalesMan : [];
      if (items.length <= 0 && typeof scope.toggleTree === 'function') {
        scope.toggleTree('handlerName');
        if (!root.$$phase) {
          root.$apply();
        }
        await new Promise((resolve) => setTimeout(resolve, 1500));
        items = Array.isArray(scope.allSalesMan) ? scope.allSalesMan : [];
      }
      closeTrees();
      if (!root.$$phase) {
        root.$apply();
      }
      return {
        ok: true,
        candidates: items.map((item) => ({
          userCode: item?.userCode || '',
          userName: item?.userName || '',
        })),
      };
    })()
    """
    try:
        raw_result = page.evaluate(f"(async () => JSON.stringify(await {script}))()")
    except PlaywrightError as exc:
        return {"ok": False, "reason": "handler_candidates_failed", "detail": str(exc)}
    try:
        result = json.loads(raw_result) if isinstance(raw_result, str) and raw_result else {}
    except json.JSONDecodeError:
        result = {}
    page.wait_for_timeout(wait_ms)
    if isinstance(result, dict):
        return result
    return {"ok": False, "reason": "empty_result"}


def _apply_bpic_handler_selection(
    page: Page,
    *,
    value: str,
    wait_ms: int = 1800,
) -> dict[str, Any]:
    candidates_result = _query_bpic_handler_candidates(page, wait_ms=wait_ms)
    if not candidates_result.get("ok"):
        return candidates_result
    candidates = candidates_result.get("candidates")
    if not isinstance(candidates, list):
        return {"ok": False, "reason": "invalid_candidates"}
    requested_code, requested_name = _parse_bpic_lookup_value(value)
    selected_item = _select_bpic_lookup_candidate(
        [item for item in candidates if isinstance(item, dict)],
        requested_value=value,
        code_key="userCode",
        name_key="userName",
        fallback_first=not bool(requested_code or requested_name),
    )
    if selected_item is None:
        return {
            "ok": False,
            "reason": "handler_not_found",
            "candidate_count": len(candidates),
        }
    payload = json.dumps(
        {
            "userCode": str(selected_item.get("userCode") or ""),
            "userName": str(selected_item.get("userName") or ""),
        },
        ensure_ascii=False,
    )
    script = """
    (async () => {
      const target = __PAYLOAD__;
      if (!window.angular) {
        return { ok: false, reason: 'missing_angular' };
      }
      const scope = window.angular.element(document.querySelector('#handlerName') || document.body).scope();
      const injector = window.angular.element(document.body).injector();
      if (!scope || !injector) {
        return { ok: false, reason: 'missing_scope_or_injector' };
      }
      const root = injector.get('$rootScope');
      const ownerScope = (prop) => {
        let current = scope;
        while (current) {
          if (Object.prototype.hasOwnProperty.call(current, prop)) {
            return current;
          }
          current = current.$parent;
        }
        return scope;
      };
      const setScopeValue = (prop, value) => {
        ownerScope(prop)[prop] = value;
      };
      const closeTrees = () => {
        setScopeValue('hideTree', true);
        setScopeValue('handlerNameTree', true);
        setScopeValue('agentNameTree', true);
        setScopeValue('empNameTree', true);
        setScopeValue('underUnitNameTree', true);
        setScopeValue('carShopNameTree', true);
        setScopeValue('intermediaryAgentNameTree', true);
        setScopeValue('salesAgentTree', true);
        setScopeValue('identifyVipTree', true);
      };
      const items = Array.isArray(scope.allSalesMan) ? scope.allSalesMan : [];
      const item = items.find((candidate) => String(candidate?.userCode || '') === target.userCode)
        || items.find((candidate) => String(candidate?.userName || '') === target.userName);
      if (!item || typeof scope.setOrganizationTreeNode !== 'function') {
        return { ok: false, reason: 'handler_apply_not_found' };
      }
      setScopeValue('handlerNameTree', false);
      scope.setOrganizationTreeNode('handler', item);
      closeTrees();
      if (!root.$$phase) {
        root.$apply();
      }
      return {
        ok: true,
        selected: scope.infoToView?.handlerName || '',
        saleInfo: {
          handlerCode: scope.proposal?.saleInfo?.handlerCode || '',
          handlerPhone: scope.proposal?.saleInfo?.handlerPhone || '',
        },
      };
    })()
    """
    try:
        raw_result = page.evaluate(f"(async () => JSON.stringify(await {script.replace('__PAYLOAD__', payload)}))()")
    except PlaywrightError as exc:
        return {"ok": False, "reason": "handler_apply_failed", "detail": str(exc)}
    try:
        result = json.loads(raw_result) if isinstance(raw_result, str) and raw_result else {}
    except json.JSONDecodeError:
        result = {}
    page.wait_for_timeout(wait_ms)
    if not isinstance(result, dict):
        return {"ok": False, "reason": "empty_result"}
    result["requested_value"] = value
    result["match_mode"] = selected_item.get("_match_mode")
    result["candidate_count"] = len(candidates)
    result["selected_candidate"] = {
        "userCode": selected_item.get("userCode"),
        "userName": selected_item.get("userName"),
    }
    return result


def _apply_bpic_identify_info_selection(
    page: Page,
    *,
    preferred_type: str = "001",
    preferred_detail: str = "00010",
    wait_ms: int = 1800,
) -> dict[str, Any]:
    payload = json.dumps(
        {
            "preferred_type": preferred_type,
            "preferred_detail": preferred_detail,
        },
        ensure_ascii=False,
    )
    probe_script = """
    (async () => {
      const { preferred_type } = __PAYLOAD__;
      if (!window.angular) {
        return { ok: false, reason: 'missing_angular' };
      }
      const scope = window.angular.element(document.querySelector('#identifyDetail') || document.body).scope();
      const injector = window.angular.element(document.body).injector();
      if (!scope || !injector) {
        return { ok: false, reason: 'missing_scope_or_injector' };
      }
      const root = injector.get('$rootScope');
      scope.proposal.saleInfo.identifyType = preferred_type || scope.proposal.saleInfo.identifyType || '001';
      if (typeof scope.changeIdentifyType === 'function') {
        scope.changeIdentifyType(scope.proposal.saleInfo.identifyType);
      }
      if (!root.$$phase) {
        root.$apply();
      }
      await new Promise((resolve) => setTimeout(resolve, 900));
      const details = Array.isArray(scope.identifyDetailList) ? scope.identifyDetailList : [];
      const results = [];
      for (const detail of details) {
        scope.proposal.saleInfo.identifyDetail = detail?.c_CDE || '';
        if (typeof scope.changeIdentifyDetail === 'function') {
          scope.changeIdentifyDetail();
        }
        if (!root.$$phase) {
          root.$apply();
        }
        await new Promise((resolve) => setTimeout(resolve, 300));
        const infoList = (Array.isArray(scope.infoToView?.identifyInfoList) ? scope.infoToView.identifyInfoList : []).filter(
          (item) => item?.c_IDTF_TYP === scope.proposal.saleInfo.identifyType && item?.c_IDTF_DTL === scope.proposal.saleInfo.identifyDetail
        );
        results.push({
          detail_code: detail?.c_CDE || '',
          detail_name: detail?.c_DISP_CDE || '',
          info_count: infoList.length,
          first_info_code: infoList[0]?.c_IDTF_CDE || '',
          first_info_name: infoList[0]?.c_IDTF_NME || '',
        });
      }
      return {
        ok: true,
        identify_type: scope.proposal.saleInfo.identifyType || '',
        detail_candidates: results,
      };
    })()
    """
    try:
        raw_probe = page.evaluate(f"(async () => JSON.stringify(await {probe_script.replace('__PAYLOAD__', payload)}))()")
    except PlaywrightError as exc:
        return {"ok": False, "reason": "identify_probe_failed", "detail": str(exc)}
    try:
        probe_result = json.loads(raw_probe) if isinstance(raw_probe, str) and raw_probe else {}
    except json.JSONDecodeError:
        probe_result = {}
    if not isinstance(probe_result, dict) or not probe_result.get("ok"):
        return probe_result if isinstance(probe_result, dict) else {"ok": False, "reason": "empty_result"}
    detail_candidates = probe_result.get("detail_candidates")
    if not isinstance(detail_candidates, list):
        return {"ok": False, "reason": "invalid_detail_candidates"}
    selected_detail = _choose_identify_detail_candidate(
        [item for item in detail_candidates if isinstance(item, dict)],
        preferred_code=preferred_detail,
    )
    if selected_detail is None:
        return {
            "ok": False,
            "reason": "identify_info_not_found",
            "identify_type": probe_result.get("identify_type"),
            "detail_candidates": detail_candidates,
        }
    apply_payload = json.dumps(
        {
            "identify_type": str(probe_result.get("identify_type") or preferred_type),
            "detail_code": str(selected_detail.get("detail_code") or ""),
        },
        ensure_ascii=False,
    )
    apply_script = """
    (async () => {
      const { identify_type, detail_code } = __PAYLOAD__;
      if (!window.angular) {
        return { ok: false, reason: 'missing_angular' };
      }
      const scope = window.angular.element(document.querySelector('#identifyDetail') || document.body).scope();
      const injector = window.angular.element(document.body).injector();
      if (!scope || !injector) {
        return { ok: false, reason: 'missing_scope_or_injector' };
      }
      const root = injector.get('$rootScope');
      scope.proposal.saleInfo.identifyType = identify_type || scope.proposal.saleInfo.identifyType || '001';
      if (typeof scope.changeIdentifyType === 'function') {
        scope.changeIdentifyType(scope.proposal.saleInfo.identifyType);
      }
      if (!root.$$phase) {
        root.$apply();
      }
      await new Promise((resolve) => setTimeout(resolve, 900));
      scope.proposal.saleInfo.identifyDetail = detail_code || scope.proposal.saleInfo.identifyDetail || '';
      if (typeof scope.changeIdentifyDetail === 'function') {
        scope.changeIdentifyDetail();
      }
      if (!root.$$phase) {
        root.$apply();
      }
      await new Promise((resolve) => setTimeout(resolve, 300));
      const infoList = (Array.isArray(scope.infoToView?.identifyInfoList) ? scope.infoToView.identifyInfoList : []).filter(
        (item) => item?.c_IDTF_TYP === scope.proposal.saleInfo.identifyType && item?.c_IDTF_DTL === scope.proposal.saleInfo.identifyDetail
      );
      const firstInfo = infoList[0] || null;
      scope.proposal.saleInfo.identifyInfo = firstInfo?.c_IDTF_CDE || '';
      if (typeof scope.updateIdentifyVip === 'function') {
        scope.updateIdentifyVip();
      }
      if (!root.$$phase) {
        root.$apply();
      }
      return {
        ok: true,
        identify_type: scope.proposal.saleInfo.identifyType || '',
        identify_detail: scope.proposal.saleInfo.identifyDetail || '',
        identify_info: scope.proposal.saleInfo.identifyInfo || '',
        identify_info_label: firstInfo ? `${firstInfo.c_IDTF_CDE || ''}-${firstInfo.c_IDTF_NME || ''}` : '',
      };
    })()
    """
    try:
        raw_apply = page.evaluate(f"(async () => JSON.stringify(await {apply_script.replace('__PAYLOAD__', apply_payload)}))()")
    except PlaywrightError as exc:
        return {"ok": False, "reason": "identify_apply_failed", "detail": str(exc)}
    try:
        apply_result = json.loads(raw_apply) if isinstance(raw_apply, str) and raw_apply else {}
    except json.JSONDecodeError:
        apply_result = {}
    page.wait_for_timeout(wait_ms)
    if not isinstance(apply_result, dict):
        return {"ok": False, "reason": "empty_result"}
    apply_result["preferred_detail"] = preferred_detail
    apply_result["selected_detail"] = {
        "detail_code": selected_detail.get("detail_code"),
        "detail_name": selected_detail.get("detail_name"),
        "info_count": selected_detail.get("info_count"),
    }
    apply_result["detail_candidates"] = detail_candidates
    return apply_result


def _select_lookup_tree_value(
    page: Page,
    *,
    toggle_selector: str,
    item_selector: str,
    value: str,
    wait_ms: int = 1800,
) -> dict[str, Any]:
    toggle = page.locator(toggle_selector)
    if toggle.count() <= 0:
        return {"ok": False, "reason": "missing_toggle"}

    try:
        toggle.first.click(force=True)
    except PlaywrightError as exc:
        return {"ok": False, "reason": "toggle_click_failed", "detail": str(exc)}

    page.wait_for_timeout(1200)
    code, name = _parse_bpic_lookup_value(value)
    items = page.locator(item_selector)
    try:
        item_count = items.count()
    except PlaywrightError as exc:
        return {"ok": False, "reason": "list_read_failed", "detail": str(exc)}

    selected_text: str | None = None
    for index in range(item_count):
        item = items.nth(index)
        try:
            if not item.is_visible():
                continue
            item_text = " ".join(item.inner_text().split()).strip()
        except PlaywrightError:
            continue
        if not _matches_bpic_lookup_text(item_text, code=code, name=name):
            continue
        try:
            item.click(force=True)
        except PlaywrightError as exc:
            return {"ok": False, "reason": "item_click_failed", "detail": str(exc), "candidate": item_text}
        selected_text = item_text
        page.wait_for_timeout(wait_ms)
        break

    if selected_text is None:
        return {
            "ok": False,
            "reason": "no_matching_item",
            "code": code,
            "name": name,
        }

    return {
        "ok": True,
        "selected": selected_text,
        "code": code,
        "name": name,
    }


def _apply_angular_typeahead_selection(
    page: Page,
    *,
    selector: str,
    value: str,
    kind: str,
    wait_ms: int = 1800,
) -> dict[str, Any]:
    payload = json.dumps({"selector": selector, "value": value, "kind": kind}, ensure_ascii=False)
    script = """
    (async () => {
      const { selector, value, kind } = __PAYLOAD__;
      const el = document.querySelector(selector);
      if (!el || !window.angular) {
        return { ok: false, reason: 'missing_element_or_angular' };
      }
      const scope = window.angular.element(el).scope();
      const injector = window.angular.element(document.body).injector();
      if (!scope || !injector) {
        return { ok: false, reason: 'missing_scope_or_injector' };
      }
      const root = injector.get('$rootScope');
      const ownerScope = (prop) => {
        let current = scope;
        while (current) {
          if (Object.prototype.hasOwnProperty.call(current, prop)) {
            return current;
          }
          current = current.$parent;
        }
        return scope;
      };
      const setScopeValue = (prop, value) => {
        ownerScope(prop)[prop] = value;
      };
      const normalize = (input) => String(input || '').replace(/\\s+/g, ' ').trim();
      const parseCodeName = (input) => {
        const normalized = normalize(input);
        const doubleIndex = normalized.indexOf('--');
        if (doubleIndex > 0) {
          return {
            code: normalize(normalized.slice(0, doubleIndex)),
            name: normalize(normalized.slice(doubleIndex + 2)),
          };
        }
        const singleIndex = normalized.indexOf('-');
        if (singleIndex > 0) {
          return {
            code: normalize(normalized.slice(0, singleIndex)),
            name: normalize(normalized.slice(singleIndex + 1)),
          };
        }
        return { code: '', name: normalized };
      };
      const targetParts = parseCodeName(value);
      const queryCandidates = [
        targetParts.code,
        targetParts.name,
        normalize(value),
      ].filter((item, index, items) => item && items.indexOf(item) === index);
      const queryItems = async (fetcher) => {
        for (let index = 0; index < queryCandidates.length; index += 1) {
          const items = await fetcher(queryCandidates[index]) || [];
          if (items.length > 0) {
            return items;
          }
        }
        return [];
      };
      const toCandidates = (code, name) => {
        const codeValue = normalize(code);
        const nameValue = normalize(name);
        return [
          `${codeValue}-${nameValue}`,
          `${codeValue}--${nameValue}`,
          nameValue,
          codeValue,
        ];
      };
      const exactIndex = (items, formatter, extractor) => {
        const normalizedTarget = normalize(value);
        for (let index = 0; index < items.length; index += 1) {
          const formatted = normalize(formatter(items[index]));
          const extracted = extractor(items[index]);
          const candidates = toCandidates(extracted.code, extracted.name);
          if (formatted === normalizedTarget || candidates.indexOf(normalizedTarget) >= 0) {
            return index;
          }
        }
        return items.length > 0 ? 0 : -1;
      };

      if (kind === 'department') {
        const items = await queryItems((keyword) => scope.getComInfo(keyword));
        const index = exactIndex(
          items,
          (item) => `${item.comCode}-${item.comName}`,
          (item) => ({ code: item.comCode, name: item.comName }),
        );
        if (index < 0) {
          return { ok: false, reason: 'department_not_found' };
        }
        const item = items[index];
        scope.infoToView.comName = `${item.comCode}-${item.comName}`;
        scope.chooseComCode(scope.infoToView.comName);
        if (typeof scope.verifyPolicyCity === 'function') {
          scope.verifyPolicyCity();
        }
      }

      if (kind === 'agent') {
        const agentKeyword = queryCandidates[0] || normalize(value);
        const items = scope.filterAgent(agentKeyword) || [];
        const index = exactIndex(
          items,
          (item) => `${item.agentCode}-${item.agentName}`,
          (item) => ({ code: item.agentCode, name: item.agentName }),
        );
        if (index < 0) {
          return { ok: false, reason: 'agent_not_found' };
        }
        const item = items[index];
        scope.infoToView.agentName = `${item.agentCode}-${item.agentName}`;
        scope.chooseAgent(scope.infoToView.agentName);
        if (typeof scope.setSalesAndProfessionalNo === 'function') {
          scope.setSalesAndProfessionalNo(scope.proposal?.saleInfo?.businessCategories2);
        }
      }

      if (kind === 'handler') {
        if (typeof scope.setSalesAndProfessionalNo === 'function') {
          scope.setSalesAndProfessionalNo(scope.proposal?.saleInfo?.businessCategories2);
        }
        setScopeValue('hideTree', true);
        setScopeValue('handlerNameTree', true);
        setScopeValue('agentNameTree', true);
        setScopeValue('empNameTree', true);
        if (!root.$$phase) {
          root.$apply();
        }
        await new Promise((resolve) => setTimeout(resolve, 1500));
        const items = await queryItems((keyword) => scope.searchSalesMan(keyword, 'handlerName'));
        const index = exactIndex(
          items,
          (item) => `${item.userCode}-${item.userName}`,
          (item) => ({ code: item.userCode, name: item.userName }),
        );
        if (index < 0) {
          return { ok: false, reason: 'handler_not_found' };
        }
        const item = items[index];
        scope.infoToView.handlerName = `${item.userCode}-${item.userName}`;
        scope.chooseSalesMan(scope.infoToView.handlerName, index, 'handlerName');
      }

      if (!root.$$phase) {
        root.$apply();
      }
      return {
        ok: true,
        selected: el.value || '',
        saleInfo: {
          comCode: scope.proposal?.saleInfo?.comCode || '',
          agentCode: scope.proposal?.saleInfo?.agentCode || '',
          agreementNo: scope.proposal?.saleInfo?.agreementNo || '',
          handlerCode: scope.proposal?.saleInfo?.handlerCode || '',
          handlerPhone: scope.proposal?.saleInfo?.handlerPhone || '',
          cityCode: scope.proposal?.saleInfo?.cityCode || '',
          countyCode: scope.proposal?.saleInfo?.countyCode || '',
        },
      };
    })()
    """
    try:
        raw_result = page.evaluate(f"(async () => JSON.stringify(await {script.replace('__PAYLOAD__', payload)}))()")
    except PlaywrightError as exc:
        return {"ok": False, "reason": "angular_apply_failed", "detail": str(exc)}
    try:
        result = json.loads(raw_result) if isinstance(raw_result, str) and raw_result else {}
    except json.JSONDecodeError:
        result = {}
    page.wait_for_timeout(wait_ms)
    if isinstance(result, dict):
        selected = result.get("selected")
        if not selected:
            result["selected"] = _locator_input_value(page, selector)
        return result
    return {"ok": True, "selected": _locator_input_value(page, selector)}


def _capture_bpic_sale_info(page: Page) -> dict[str, Any]:
    script = """
    (() => {
      if (!window.angular) {
        return {};
      }
      const element = document.querySelector('#comName')
        || document.querySelector("input[ng-model='infoToView.agentName']")
        || document.body;
      const scope = window.angular.element(element).scope();
      if (!scope) {
        return {};
      }
      return {
        com_code: scope.proposal?.saleInfo?.comCode || '',
        city_code: scope.proposal?.saleInfo?.cityCode || '',
        county_code: scope.proposal?.saleInfo?.countyCode || '',
        agent_code: scope.proposal?.saleInfo?.agentCode || '',
        agreement_no_model: scope.proposal?.saleInfo?.agreementNo || '',
        handler_code: scope.proposal?.saleInfo?.handlerCode || '',
        handler_phone_model: scope.proposal?.saleInfo?.handlerPhone || '',
        business_attribute_model: scope.proposal?.saleInfo?.businessAttribute || '',
        department_display: scope.infoToView?.comName || '',
        agent_display: scope.infoToView?.agentName || '',
        handler_display: scope.infoToView?.handlerName || '',
      };
    })()
    """
    try:
        raw_result = page.evaluate(f"JSON.stringify({script})")
    except PlaywrightError:
        return {}
    if not isinstance(raw_result, str) or not raw_result:
        return {}
    try:
        result = json.loads(raw_result)
    except json.JSONDecodeError:
        return {}
    return result if isinstance(result, dict) else {}


def _capture_bpic_calculation_state(page: Page) -> dict[str, Any]:
    script = """
    (() => {
      if (!window.angular) {
        return {};
      }
      const scope = window.angular.element(document.querySelector("ng-form[name='formProposal']") || document.body).scope();
      const formProposal = scope?.formProposal;
      const calculateButton = document.querySelector("button[ng-click='calculate();queryQuoteList()']");
      const submitButton = document.querySelector("button[ng-click='submit()']");
      const invalidForms = [];
      const pushIfInvalid = (name, form) => {
        if (form && form.$invalid) {
          invalidForms.push(name);
        }
      };
      pushIfInvalid('formProposal', formProposal);
      pushIfInvalid('formChannel.trialRequired', formProposal?.formChannel?.trialRequired);
      pushIfInvalid('formVehicle.trialRequired', formProposal?.formVehicle?.trialRequired);
      pushIfInvalid('formVehicle.trialRequired1', formProposal?.formVehicle?.trialRequired1);
      pushIfInvalid('formVehicle.trialRequired2', formProposal?.formVehicle?.trialRequired2);
      pushIfInvalid('formClient.trialRequired', formProposal?.formClient?.trialRequired);
      pushIfInvalid('formClient.trialRequired1', formProposal?.formClient?.trialRequired1);
      pushIfInvalid('formCoverage.trialRequired', formProposal?.formCoverage?.trialRequired);
      pushIfInvalid('formCoverage.trialRequired1', formProposal?.formCoverage?.trialRequired1);
      pushIfInvalid('formCoverage.trialRequired2', formProposal?.formCoverage?.trialRequired2);
      pushIfInvalid('formCoverage.trialRequired3', formProposal?.formCoverage?.trialRequired3);
      pushIfInvalid('formCoverage.trialRequired4', formProposal?.formCoverage?.trialRequired4);
      pushIfInvalid('formCoverage.trialRequired5', formProposal?.formCoverage?.trialRequired5);
      return {
        calculate_disabled: calculateButton?.disabled ?? null,
        submit_disabled: submitButton?.disabled ?? null,
        calculate_overlay_visible: !!document.querySelector("div[ng-if*='BI.coverage.length<1'][style*='width:93px']"),
        submit_overlay_visible: !!document.querySelector("div[ng-if='!infoToView.isCalculate || formProposal.$invalid ||trial']"),
        invalid_forms: invalidForms,
        form_proposal_invalid: formProposal?.$invalid ?? null,
        trial: scope?.trial ?? null,
        is_calculate: scope?.infoToView?.isCalculate ?? null,
        usage_type_approved: scope?.infoToView?.usageTypeApproved ?? null,
        in_show_view: scope?.infoToView?.inShowView ?? null,
        bi_coverage_length: Array.isArray(scope?.BI?.coverage) ? scope.BI.coverage.length : null,
        di_coverage_length: Array.isArray(scope?.DI?.coverage) ? scope.DI.coverage.length : null,
      };
    })()
    """
    try:
        raw_result = page.evaluate(f"JSON.stringify({script})")
    except PlaywrightError:
        return {}
    if not isinstance(raw_result, str) or not raw_result:
        return {}
    try:
        result = json.loads(raw_result)
    except json.JSONDecodeError:
        return {}
    return result if isinstance(result, dict) else {}


def _capture_bpic_calculation_feedback(
    page: Page,
    *,
    dialogs: list[dict[str, Any]],
    dialog_start_index: int,
) -> dict[str, Any]:
    page_text = _page_text_sample(page, limit=3000)
    warnings = _collect_visible_warning_lines(page)
    modal_state = _capture_bpic_submit_modal_state(page)
    new_dialogs = [dict(item) for item in dialogs[dialog_start_index:]]

    duplicate_hint_texts: list[str] = []
    validation_feedback_texts: list[str] = []

    for dialog in new_dialogs:
        message = str(dialog.get("message") or "").strip()
        if not message:
            continue
        if any(token in message for token in BPIC_CALCULATION_DUPLICATE_TOKENS):
            duplicate_hint_texts.append(message)
        else:
            validation_feedback_texts.append(message)

    for warning in warnings:
        if any(token in warning for token in BPIC_CALCULATION_DUPLICATE_TOKENS):
            if warning not in duplicate_hint_texts:
                duplicate_hint_texts.append(warning)
        elif warning not in validation_feedback_texts:
            validation_feedback_texts.append(warning)

    for line in page_text.splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        if any(token in candidate for token in BPIC_CALCULATION_DUPLICATE_TOKENS):
            if candidate not in duplicate_hint_texts:
                duplicate_hint_texts.append(candidate)

    has_order_no = bool(str(modal_state.get("order_no") or "").strip())
    possible_duplicate_hint = bool(duplicate_hint_texts)
    likely_data_correct = bool(possible_duplicate_hint or has_order_no)
    calculating_in_progress = "正在努力计算保费" in page_text or "努力计算保费" in page_text

    if possible_duplicate_hint:
        outcome = "duplicate_hint"
    elif validation_feedback_texts:
        outcome = "validation_feedback"
    elif has_order_no:
        outcome = "order_hint"
    elif calculating_in_progress:
        outcome = "calculating_in_progress"
    else:
        outcome = "no_feedback"

    return {
        "outcome": outcome,
        "likely_data_correct": likely_data_correct,
        "possible_duplicate_hint": possible_duplicate_hint,
        "duplicate_hint_texts": duplicate_hint_texts[:20],
        "validation_feedback_texts": validation_feedback_texts[:20],
        "new_dialogs": new_dialogs,
        "warnings": warnings,
        "modal_state": modal_state,
        "page_text_sample": page_text,
        "has_order_no": has_order_no,
        "calculating_in_progress": calculating_in_progress,
    }


def _attempt_bpic_premium_calculation(
    page: Page,
    *,
    dialogs: list[dict[str, Any]],
    dialog_start_index: int,
    vehicle_identity_baseline: dict[str, Any] | None = None,
    timeout_ms: int = 8000,
) -> dict[str, Any]:
    calculate_selector = "button[ng-click='calculate();queryQuoteList()']"
    before_state = _capture_bpic_calculation_state(page)
    warnings = _collect_visible_warning_lines(page)
    modal_state = _capture_bpic_submit_modal_state(page)
    page_text_sample = _page_text_sample(page, limit=1000)
    vehicle_identity_validation = _validate_bpic_vehicle_identity_before_calculation(
        page,
        vehicle_identity_baseline=vehicle_identity_baseline,
    )

    if bool(before_state.get("calculate_disabled")) or bool(before_state.get("calculate_overlay_visible")):
        return {
            "attempted": False,
            "clicked": False,
            "reason": "calculate_not_ready",
            "before_state": before_state,
            "after_state": before_state,
            "warnings": warnings,
            "modal_state": modal_state,
            "page_text_sample": page_text_sample,
            "vehicle_identity_validation": vehicle_identity_validation,
            "feedback": {
                "outcome": "not_ready",
                "warnings": warnings,
                "modal_state": modal_state,
                "page_text_sample": page_text_sample,
            },
        }
    if bool(vehicle_identity_validation.get("blocked")):
        return {
            "attempted": False,
            "clicked": False,
            "reason": "vehicle_identity_validation_failed",
            "before_state": before_state,
            "after_state": before_state,
            "warnings": warnings,
            "modal_state": modal_state,
            "page_text_sample": page_text_sample,
            "vehicle_identity_validation": vehicle_identity_validation,
            "feedback": {
                "outcome": "vehicle_identity_validation_failed",
                "warnings": warnings,
                "modal_state": modal_state,
                "page_text_sample": page_text_sample,
            },
        }

    try:
        page.locator(calculate_selector).first.click()
    except PlaywrightError as exc:
        return {
            "attempted": True,
            "clicked": False,
            "reason": "calculate_click_failed",
            "before_state": before_state,
            "after_state": before_state,
            "warnings": warnings,
            "modal_state": modal_state,
            "page_text_sample": page_text_sample,
            "vehicle_identity_validation": vehicle_identity_validation,
            "error": str(exc),
        }

    wait_rounds = max(1, int(timeout_ms / 1000))
    after_state = before_state
    feedback: dict[str, Any] = {
        "outcome": "no_feedback",
        "warnings": [],
        "modal_state": {},
        "page_text_sample": "",
    }
    reason = "timeout_waiting_final_feedback"
    for _ in range(wait_rounds):
        page.wait_for_timeout(1000)
        after_state = _capture_bpic_calculation_state(page)
        feedback = _capture_bpic_calculation_feedback(
            page,
            dialogs=dialogs,
            dialog_start_index=dialog_start_index,
        )
        if feedback["outcome"] in {"duplicate_hint", "validation_feedback"}:
            reason = "warning_feedback"
            break
        if feedback["outcome"] == "order_hint":
            reason = "order_hint"
            break
        if bool(after_state.get("is_calculate")):
            reason = "calculated"
            break
        if feedback["outcome"] == "calculating_in_progress":
            continue
        if feedback["outcome"] == "no_feedback":
            continue

    return {
        "attempted": True,
        "clicked": True,
        "reason": reason,
        "before_state": before_state,
        "after_state": after_state,
        "warnings": feedback.get("warnings") or [],
        "modal_state": feedback.get("modal_state") or {},
        "page_text_sample": feedback.get("page_text_sample") or "",
        "vehicle_identity_validation": vehicle_identity_validation,
        "feedback": feedback,
    }


def _capture_bpic_premium_breakdown(page: Page) -> dict[str, str]:
    script = """
    (() => {
      const labels = ['交强险保费', '商业险保费', '总保费', '车船税', '非车险保费', '总金额'];
      const text = document.body && document.body.innerText ? document.body.innerText.replace(/\\u00A0/g, ' ') : '';
      const result = {};
      for (const label of labels) {
        const pattern = new RegExp(label + '\\\\s*[￥¥]?\\\\s*([0-9]+(?:\\\\.[0-9]{1,2})?)');
        const match = text.match(pattern);
        if (match && match[1]) {
          result[label] = match[1];
        }
      }
      return result;
    })()
    """
    try:
        result = page.evaluate(script)
    except PlaywrightError:
        return {}
    if not isinstance(result, dict):
        return {}
    return {
        str(key): str(value).strip()
        for key, value in result.items()
        if str(key).strip() and str(value).strip()
    }


def _capture_bpic_underwrite_result(page: Page) -> dict[str, Any]:
    script = """
    (() => {
      const bodyText = document.body && document.body.innerText ? document.body.innerText : '';
      const safeText = (value) => {
        if (value === undefined || value === null) {
          return '';
        }
        return String(value).trim();
      };
      const orderMatch = bodyText.match(/订单号[:：]\\s*([^\\s]+)/);
      const proposalMatches = Array.from(bodyText.matchAll(/投保单号[:：]\\s*([^\\s]+)/g)).map((item) => safeText(item[1])).filter(Boolean);
      let scope = null;
      if (window.angular) {
        try {
          scope = window.angular.element(document.body).scope();
        } catch (error) {
          scope = null;
        }
      }
      const underwriteInfo = scope && scope.underwriteInfo ? scope.underwriteInfo : {};
      const proposal = scope && scope.proposal ? scope.proposal : {};
      const CI = scope && scope.CI ? scope.CI : {};
      const BI = scope && scope.BI ? scope.BI : {};
      const DI = scope && scope.DI ? scope.DI : {};
      const TA = scope && scope.TA ? scope.TA : {};
      return {
        submit_flag: safeText(scope && scope.submitFlag),
        submit_display_mode: safeText(scope && scope.submitDisplayMode),
        order_no: safeText(underwriteInfo.businessNo) || safeText(proposal.businessMain && proposal.businessMain.businessNo) || (orderMatch ? safeText(orderMatch[1]) : ''),
        proposal_no_ci: safeText(underwriteInfo.proposalNoCI) || safeText(CI.contractMain && CI.contractMain.proposalNo),
        proposal_no_bi: safeText(underwriteInfo.proposalNoBI) || safeText(BI.contractMain && BI.contractMain.proposalNo),
        proposal_no_di: safeText(underwriteInfo.proposalNoDI) || safeText(DI.contractMain && DI.contractMain.proposalNo),
        proposal_no_ta: safeText(underwriteInfo.proposalNoTA) || safeText(TA.contractMain && TA.contractMain.proposalNo),
        proposal_numbers_from_text: proposalMatches,
        submit_message_ci: safeText(underwriteInfo.submitMessageCI),
        submit_message_bi: safeText(underwriteInfo.submitMessageBI),
        submit_message_di: safeText(underwriteInfo.submitMessageDI),
        submit_message_ta: safeText(underwriteInfo.submitMessageTA),
      };
    })()
    """
    try:
        result = page.evaluate(script)
    except PlaywrightError:
        return {}
    if not isinstance(result, dict):
        return {}

    proposal_numbers: dict[str, str] = {}
    for risk_code in ("ci", "bi", "di", "ta"):
        value = str(result.get(f"proposal_no_{risk_code}") or "").strip()
        if value:
            proposal_numbers[risk_code] = value
    for index, value in enumerate(result.get("proposal_numbers_from_text") or [], start=1):
        resolved = str(value or "").strip()
        if resolved and resolved not in proposal_numbers.values():
            proposal_numbers[f"text_{index}"] = resolved

    normalized = {
        "submit_flag": str(result.get("submit_flag") or "").strip(),
        "submit_display_mode": str(result.get("submit_display_mode") or "").strip(),
        "order_no": str(result.get("order_no") or "").strip(),
        "proposal_numbers": proposal_numbers,
        "submit_messages": {
            risk_code: str(result.get(f"submit_message_{risk_code}") or "").strip()
            for risk_code in ("ci", "bi", "di", "ta")
            if str(result.get(f"submit_message_{risk_code}") or "").strip()
        },
    }
    return normalized


def _capture_bpic_submission_feedback(
    page: Page,
    *,
    dialogs: list[dict[str, Any]],
    dialog_start_index: int,
) -> dict[str, Any]:
    page_text = _page_text_sample(page, limit=4000)
    warnings = _collect_visible_warning_lines(page)
    modal_state = _capture_bpic_submit_modal_state(page)
    modal_text = _capture_bpic_visible_modal_text(page)
    underwrite_result = _capture_bpic_underwrite_result(page)
    new_dialogs = [dict(item) for item in dialogs[dialog_start_index:]]
    validation_feedback_texts: list[str] = []

    for dialog in new_dialogs:
        message = str(dialog.get("message") or "").strip()
        if message:
            validation_feedback_texts.append(message)
    for warning in warnings:
        if warning not in validation_feedback_texts:
            validation_feedback_texts.append(warning)

    order_no = str(underwrite_result.get("order_no") or modal_state.get("order_no") or "").strip()
    proposal_numbers = (
        dict(underwrite_result.get("proposal_numbers"))
        if isinstance(underwrite_result.get("proposal_numbers"), dict)
        else {}
    )
    submit_display_mode = str(
        underwrite_result.get("submit_display_mode") or modal_state.get("submit_display_mode") or ""
    ).strip()
    submit_flag = str(underwrite_result.get("submit_flag") or modal_state.get("submit_flag") or "").strip()
    submit_messages = (
        dict(underwrite_result.get("submit_messages"))
        if isinstance(underwrite_result.get("submit_messages"), dict)
        else {}
    )

    if submit_display_mode in {"SUCCESS", "JustASUCCESS"} and (order_no or proposal_numbers):
        outcome = "submitted"
    elif submit_display_mode == "WARN" and (order_no or proposal_numbers):
        outcome = "submitted_with_warning"
    elif submit_display_mode == "PROGRESS":
        outcome = "submitting_in_progress"
    elif submit_display_mode == "ERROR" or validation_feedback_texts:
        outcome = "validation_feedback"
    elif order_no or proposal_numbers:
        outcome = "order_hint"
    else:
        outcome = "no_feedback"

    return {
        "outcome": outcome,
        "order_no": order_no,
        "proposal_numbers": proposal_numbers,
        "submit_flag": submit_flag,
        "submit_display_mode": submit_display_mode,
        "submit_messages": submit_messages,
        "new_dialogs": new_dialogs,
        "warnings": warnings,
        "validation_feedback_texts": validation_feedback_texts[:20],
        "modal_state": modal_state,
        "modal_text": modal_text,
        "page_text_sample": page_text,
        "likely_submitted": bool(order_no or proposal_numbers),
    }


def _attempt_bpic_underwriting_submission(
    page: Page,
    *,
    dialogs: list[dict[str, Any]],
    dialog_start_index: int,
    timeout_ms: int = 20000,
) -> dict[str, Any]:
    submit_selector = "button[ng-click='submit()']"
    before_state = _capture_bpic_calculation_state(page)
    before_premium_breakdown = _capture_bpic_premium_breakdown(page)
    if bool(before_state.get("submit_disabled")):
        feedback = _capture_bpic_submission_feedback(
            page,
            dialogs=dialogs,
            dialog_start_index=dialog_start_index,
        )
        return {
            "attempted": False,
            "clicked": False,
            "reason": "submit_not_ready",
            "before_state": before_state,
            "after_state": before_state,
            "before_premium_breakdown": before_premium_breakdown,
            "after_premium_breakdown": before_premium_breakdown,
            "feedback": feedback,
        }

    try:
        page.locator(submit_selector).first.click()
    except PlaywrightError as exc:
        feedback = _capture_bpic_submission_feedback(
            page,
            dialogs=dialogs,
            dialog_start_index=dialog_start_index,
        )
        feedback_outcome = str(feedback.get("outcome") or "").strip()
        return {
            "attempted": feedback_outcome not in {"order_hint", "validation_feedback"},
            "clicked": False,
            "reason": (
                "submit_blocked_by_modal_feedback"
                if feedback_outcome in {"order_hint", "validation_feedback"}
                else "submit_click_failed"
            ),
            "before_state": before_state,
            "after_state": before_state,
            "before_premium_breakdown": before_premium_breakdown,
            "after_premium_breakdown": before_premium_breakdown,
            "error": str(exc),
            "feedback": feedback,
        }

    wait_rounds = max(1, int(timeout_ms / 1000))
    after_state = before_state
    after_premium_breakdown = before_premium_breakdown
    feedback = _capture_bpic_submission_feedback(
        page,
        dialogs=dialogs,
        dialog_start_index=dialog_start_index,
    )
    reason = "timeout_waiting_final_feedback"
    for _ in range(wait_rounds):
        page.wait_for_timeout(1000)
        after_state = _capture_bpic_calculation_state(page)
        after_premium_breakdown = _capture_bpic_premium_breakdown(page)
        feedback = _capture_bpic_submission_feedback(
            page,
            dialogs=dialogs,
            dialog_start_index=dialog_start_index,
        )
        if feedback["outcome"] in {"submitted", "submitted_with_warning"}:
            reason = "submitted"
            break
        if feedback["outcome"] == "order_hint":
            reason = "order_hint"
            break
        if feedback["outcome"] == "validation_feedback":
            reason = "validation_feedback"
            break
        if feedback["outcome"] == "submitting_in_progress":
            continue

    return {
        "attempted": True,
        "clicked": True,
        "reason": reason,
        "before_state": before_state,
        "after_state": after_state,
        "before_premium_breakdown": before_premium_breakdown,
        "after_premium_breakdown": after_premium_breakdown,
        "feedback": feedback,
    }


def _payment_search_url(start_url: str) -> str:
    if "#/" not in start_url:
        return start_url.rstrip("/") + "/#/paymentSearch/online/proposal/"
    prefix = start_url.split("#/", 1)[0]
    return f"{prefix}#/paymentSearch/online/proposal/"


def _payment_manage_url(start_url: str) -> str:
    if "#/" not in start_url:
        return start_url.rstrip("/") + "/#/paymentSearch/payManage/"
    prefix = start_url.split("#/", 1)[0]
    return f"{prefix}#/paymentSearch/payManage/"


def _latest_context_page(page: Page) -> Page:
    context = page.context
    pages = list(getattr(context, "pages", []) or [])
    if not pages:
        return page
    return pages[-1]


def _capture_bpic_payment_page_state(page: Page) -> dict[str, Any]:
    page_text = _page_text_sample(page, limit=3000)
    return {
        "page_url": page.url,
        "page_text_sample": page_text,
        "has_order_input": page.locator("input[placeholder='订单号']").count() > 0,
        "has_proposal_input": page.locator("input[placeholder='投保单号']").count() > 0,
        "has_charge_button": page.locator("button:has-text('收保费')").count() > 0,
        "has_pay_manage_dropdown": page.locator("button:has-text('操作')").count() > 0,
        "has_qr_container": any(
            page.locator(selector).count() > 0 for selector in ("#wechatqrcode", "#wechatqrcode img", "#wechatqrcode canvas")
        ),
    }


def _click_bpic_payment_query_button(page: Page) -> dict[str, Any]:
    candidate_selectors = (
        "form:has(input[placeholder='订单号']) a div.btn",
        "form:has(input[placeholder='订单号']) div.btn",
        "form:has(input[placeholder='订单号']) a",
    )
    for selector in candidate_selectors:
        locator = page.locator(selector)
        try:
            count = locator.count()
        except PlaywrightError as exc:
            return {"ok": False, "reason": "count_failed", "detail": str(exc), "selector": selector}
        for index in range(count):
            candidate = locator.nth(index)
            try:
                text = _normalized_text(candidate.inner_text())
                visible = candidate.is_visible()
            except PlaywrightError:
                continue
            if not visible or text != "查询":
                continue
            try:
                candidate.click(force=True)
            except PlaywrightError as exc:
                try:
                    clicked = candidate.evaluate(
                        """
                        (el) => {
                          if (!el) return false;
                          el.click();
                          return true;
                        }
                        """
                    )
                except PlaywrightError:
                    clicked = False
                if not clicked:
                    return {"ok": False, "reason": "click_failed", "detail": str(exc), "selector": selector, "label": text}
            return {"ok": True, "label": text, "selector": selector}
    return {"ok": False, "reason": "button_not_found", "label": "查询"}


def _click_bpic_confirm_payment(page: Page) -> dict[str, Any]:
    primary_result = _click_first_visible_button(
        page,
        labels=("确认支付",),
        selector="button, a, div.btn, input[type='button'], input[type='submit']",
    )
    if primary_result.get("ok"):
        return primary_result
    try:
        fallback_result = page.evaluate(
            """
            (() => {
              const selectors = [
                "button",
                "input[type='button']",
                "input[type='submit']",
                "a",
                "div.btn",
                "[role='button']"
              ];
              const controls = Array.from(document.querySelectorAll(selectors.join(",")));
              const normalized = (value) => (value || "").replace(/\\s+/g, "").trim();
              for (const el of controls) {
                const text = normalized(el.innerText || el.textContent || "");
                const value = normalized(el.getAttribute("value") || "");
                const ariaLabel = normalized(el.getAttribute("aria-label") || "");
                const title = normalized(el.getAttribute("title") || "");
                const label = text || value || ariaLabel || title;
                if (label !== "确认支付") {
                  continue;
                }
                try {
                  el.click();
                  return { ok: true, label, strategy: "dom_click" };
                } catch (error) {
                  return { ok: false, reason: "dom_click_failed", detail: String(error || "") };
                }
              }
              return { ok: false, reason: "button_not_found" };
            })()
            """
        )
    except PlaywrightError as exc:
        return {
            "ok": False,
            "reason": str(primary_result.get("reason") or "button_not_found"),
            "detail": primary_result.get("detail"),
            "fallback_error": str(exc),
        }
    if isinstance(fallback_result, dict) and fallback_result.get("ok"):
        return dict(fallback_result)
    result: dict[str, Any] = dict(primary_result)
    if isinstance(fallback_result, dict):
        result["fallback_result"] = fallback_result
    return result


def _ensure_first_payment_result_selected(page: Page) -> dict[str, Any]:
    locator = page.locator("tbody input[type='checkbox'], table input[type='checkbox'], input[type='checkbox']")
    try:
        count = locator.count()
    except PlaywrightError as exc:
        return {"ok": False, "reason": "count_failed", "detail": str(exc)}
    for index in range(count):
        candidate = locator.nth(index)
        try:
            if not candidate.is_visible():
                continue
            if not candidate.is_checked():
                candidate.check(force=True)
            return {"ok": True, "index": index}
        except PlaywrightError:
            continue
    return {"ok": False, "reason": "checkbox_not_found"}


def _capture_bpic_payment_qr_artifacts(
    page: Page,
    *,
    qr_image_path: Path,
    qr_share_image_path: Path,
    page_screenshot_path: Path,
    page_html_path: Path,
    last_pay_deadline: str | None,
) -> dict[str, Any]:
    page.screenshot(path=str(page_screenshot_path), full_page=True)
    page_html_path.write_text(page.content(), encoding="utf-8")

    qr_bytes: bytes | None = None
    qr_source = ""
    try:
        qr_data_url = page.evaluate(
            """
            (() => {
              const img = document.querySelector('#wechatqrcode img');
              if (img && img.src) {
                return img.src;
              }
              const canvas = document.querySelector('#wechatqrcode canvas');
              if (canvas && typeof canvas.toDataURL === 'function') {
                return canvas.toDataURL('image/png');
              }
              const qrLikeImage = Array.from(document.querySelectorAll('img')).find((node) => {
                const src = node && typeof node.src === 'string' ? node.src : '';
                if (!src.startsWith('data:image/')) {
                  return false;
                }
                return !!node.closest('#qrcode_left, .qrcode_left, .qrcode_out, .qrcode_all');
              });
              if (qrLikeImage && qrLikeImage.src) {
                return qrLikeImage.src;
              }
              return '';
            })()
            """
        )
    except PlaywrightError:
        qr_data_url = ""

    if isinstance(qr_data_url, str) and qr_data_url.startswith("data:image/"):
        try:
            qr_bytes = _decode_data_url(qr_data_url)
            qr_source = "data_url"
        except ValueError:
            qr_bytes = None

    if qr_bytes is None:
        for selector in (
            "#wechatqrcode",
            "#wechatqrcode img",
            "#wechatqrcode canvas",
            "#qrcode_left img[src^='data:image/']",
            ".qrcode_left img[src^='data:image/']",
            ".qrcode_out img[src^='data:image/']",
        ):
            locator = page.locator(selector)
            try:
                if locator.count() > 0 and locator.first.is_visible():
                    locator.first.screenshot(path=str(qr_image_path))
                    qr_source = selector
                    break
            except PlaywrightError:
                continue
    else:
        qr_image_path.write_bytes(qr_bytes)

    if not qr_image_path.exists():
        return {
            "ok": False,
            "reason": "qr_not_found",
            "page_url": page.url,
            "page_screenshot_path": str(page_screenshot_path),
            "page_html_path": str(page_html_path),
            "page_text_sample": _page_text_sample(page, limit=2000),
        }

    qr_share_source = ""
    for selector in (".qrcode_all", ".qrcode_out", "#wechatqrcode"):
        locator = page.locator(selector)
        try:
            if locator.count() > 0 and locator.first.is_visible():
                locator.first.screenshot(path=str(qr_share_image_path))
                qr_share_source = selector
                break
        except PlaywrightError:
            continue
    if not qr_share_image_path.exists() and _crop_non_white_region_from_image(
        source_image_path=page_screenshot_path,
        target_image_path=qr_share_image_path,
    ):
        qr_share_source = "page_screenshot_crop"
    if not qr_share_image_path.exists():
        _build_qr_share_image(
            qr_image_path=qr_image_path,
            share_image_path=qr_share_image_path,
            qr_expires_at=last_pay_deadline,
        )
        qr_share_source = "generated_from_qr"
    return {
        "ok": True,
        "reason": "qr_captured",
        "page_url": page.url,
        "last_pay_deadline": last_pay_deadline,
        "qr_source": qr_source,
        "qr_share_source": qr_share_source,
        "qr_image_path": str(qr_image_path),
        "qr_share_image_path": str(qr_share_image_path),
        "page_screenshot_path": str(page_screenshot_path),
        "page_html_path": str(page_html_path),
    }


def _attempt_bpic_payment_qr_flow(
    page: Page,
    *,
    base_url: str,
    order_no: str,
    proposal_no: str | None,
    output_dir: Path,
    dialogs: list[dict[str, Any]],
) -> dict[str, Any]:
    payment_page = page.context.new_page()
    _attach_dialog_collector(payment_page, dialogs)
    payment_search_target = _payment_search_url(base_url)
    payment_manage_target = _payment_manage_url(base_url)
    steps: list[dict[str, Any]] = []
    active_page = payment_page
    last_pay_deadline: str | None = None
    try:
        active_page.goto(payment_search_target, wait_until="domcontentloaded", timeout=120000)
        active_page.wait_for_timeout(3000)
        steps.append(
            {
                "action": "goto_payment_search",
                "url": payment_search_target,
                "state": _capture_bpic_payment_page_state(active_page),
            }
        )

        order_input_applied = _set_input_value(active_page, "input[placeholder='订单号']", order_no)
        steps.append(
            {
                "action": "set_input",
                "selector": "input[placeholder='订单号']",
                "value": order_no,
                "applied": order_input_applied,
            }
        )
        if not order_input_applied:
            return {
                "ok": False,
                "reason": "order_input_not_found",
                "payment_search_url": payment_search_target,
                "steps": steps,
            }

        if proposal_no:
            proposal_input_applied = _set_input_value(active_page, "input[placeholder='投保单号']", proposal_no)
            steps.append(
                {
                    "action": "set_input",
                    "selector": "input[placeholder='投保单号']",
                    "value": proposal_no,
                    "applied": proposal_input_applied,
                }
            )

        query_result = _click_bpic_payment_query_button(active_page)
        steps.append({"action": "click_query", "result": query_result})
        if not query_result.get("ok"):
            return {
                "ok": False,
                "reason": "payment_query_not_found",
                "payment_search_url": payment_search_target,
                "steps": steps,
            }

        active_page.wait_for_timeout(4000)
        steps.append({"action": "query_result_state", "state": _capture_bpic_payment_page_state(active_page)})

        checkbox_result = _ensure_first_payment_result_selected(active_page)
        steps.append({"action": "select_payment_row", "result": checkbox_result})
        if not checkbox_result.get("ok"):
            return {
                "ok": False,
                "reason": "payment_result_not_selectable",
                "steps": steps,
                "page_text_sample": _page_text_sample(active_page, limit=2000),
            }

        charge_result = _click_first_visible_button(
            active_page,
            labels=("收保费",),
            selector="button, a, div.btn, input[type='button']",
        )
        steps.append({"action": "click_charge", "result": charge_result})
        if not charge_result.get("ok"):
            return {
                "ok": False,
                "reason": "charge_button_not_found",
                "steps": steps,
            }

        active_page.wait_for_timeout(2500)
        active_page = _latest_context_page(active_page)
        _attach_dialog_collector(active_page, dialogs)
        steps.append(
            {
                "action": "after_charge_state",
                "page_url": active_page.url,
                "state": _capture_bpic_payment_page_state(active_page),
            }
        )

        online_result = _click_first_visible_button(
            active_page,
            labels=("在线支付", "二维码支付"),
            selector="button, a, li a, div.btn, input[type='button']",
        )
        steps.append({"action": "click_online_pay", "result": online_result})
        if not online_result.get("ok"):
            active_page.goto(payment_manage_target, wait_until="domcontentloaded", timeout=120000)
            active_page.wait_for_timeout(3000)
            steps.append(
                {
                    "action": "goto_payment_manage",
                    "url": payment_manage_target,
                    "state": _capture_bpic_payment_page_state(active_page),
                }
            )
            online_result = _click_first_visible_button(
                active_page,
                labels=("二维码支付", "在线支付"),
                selector="button, a, li a, div.btn, input[type='button']",
            )
            steps.append({"action": "click_online_pay_retry", "result": online_result})
            if not online_result.get("ok"):
                return {
                    "ok": False,
                    "reason": "online_pay_button_not_found",
                    "steps": steps,
                    "page_text_sample": _page_text_sample(active_page, limit=2000),
                }

        active_page.wait_for_timeout(2500)
        active_page = _latest_context_page(active_page)
        _attach_dialog_collector(active_page, dialogs)
        steps.append(
            {
                "action": "after_online_pay_state",
                "page_url": active_page.url,
                "state": _capture_bpic_payment_page_state(active_page),
            }
        )

        confirm_result = _click_bpic_confirm_payment(active_page)
        steps.append({"action": "click_confirm_pay", "result": confirm_result})
        if not confirm_result.get("ok"):
            return {
                "ok": False,
                "reason": "confirm_pay_button_not_found",
                "steps": steps,
                "page_text_sample": _page_text_sample(active_page, limit=2000),
            }

        active_page.wait_for_timeout(4000)
        active_page = _latest_context_page(active_page)
        _attach_dialog_collector(active_page, dialogs)

        payment_page_text = _page_text_sample(active_page, limit=4000)
        last_pay_match = None
        if payment_page_text:
            last_pay_match = re.search(r"请于\\s*([^\\n]+?)\\s*之前", payment_page_text)
        if last_pay_match:
            last_pay_deadline = str(last_pay_match.group(1)).strip()

        qr_result = _capture_bpic_payment_qr_artifacts(
            active_page,
            qr_image_path=output_dir / "payment-qr.png",
            qr_share_image_path=output_dir / "payment-qr-share.png",
            page_screenshot_path=output_dir / "payment-qr-page.png",
            page_html_path=output_dir / "payment-qr-page.html",
            last_pay_deadline=last_pay_deadline,
        )
        steps.append({"action": "capture_payment_qr", "result": qr_result})
        if not qr_result.get("ok"):
            return {
                "ok": False,
                "reason": str(qr_result.get("reason") or "payment_qr_capture_failed"),
                "steps": steps,
                "page_url": active_page.url,
            }

        return {
            "ok": True,
            "reason": "payment_qr_captured",
            "order_no": order_no,
            "proposal_no": proposal_no,
            "last_pay_deadline": last_pay_deadline,
            "payment_search_url": payment_search_target,
            "steps": steps,
            **qr_result,
        }
    except PlaywrightError as exc:
        snapshot_page = active_page if isinstance(active_page, Page) else payment_page
        error_screenshot_path = output_dir / "payment-flow-error.png"
        error_html_path = output_dir / "payment-flow-error.html"
        try:
            snapshot_page.screenshot(path=str(error_screenshot_path), full_page=True)
        except PlaywrightError:
            pass
        try:
            error_html_path.write_text(snapshot_page.content(), encoding="utf-8")
        except PlaywrightError:
            pass
        return {
            "ok": False,
            "reason": "payment_flow_exception",
            "error": str(exc),
            "order_no": order_no,
            "proposal_no": proposal_no,
            "payment_search_url": payment_search_target,
            "page_url": snapshot_page.url,
            "page_text_sample": _page_text_sample(snapshot_page, limit=3000),
            "error_screenshot_path": str(error_screenshot_path) if error_screenshot_path.exists() else None,
            "error_html_path": str(error_html_path) if error_html_path.exists() else None,
            "steps": steps,
        }
    finally:
        try:
            payment_page.close()
        except PlaywrightError:
            pass


def _infer_motorcycle_energy_label(vehicle_model: str | None) -> str:
    model = (vehicle_model or "").strip()
    if "电" in model:
        return "1-纯电动"
    return "0-燃油"


def _resolve_motorcycle_energy_label(
    *,
    fuel_type: str | None,
    vehicle_model: str | None,
) -> str:
    normalized_fuel_type = _normalized_text(fuel_type)
    if normalized_fuel_type:
        lowered_fuel_type = normalized_fuel_type.lower()
        if any(token in normalized_fuel_type for token in ("电", "纯电", "新能源")) or lowered_fuel_type in {
            "electric",
            "ev",
            "bev",
        }:
            return "1-纯电动"
        return "0-燃油"
    return _infer_motorcycle_energy_label(vehicle_model)


def _classify_motorcycle_license_category(
    *,
    license_category_code: str | None = None,
    license_category_text: str | None = None,
    vehicle_type_tax: str | None = None,
    vehicle_model: str | None = None,
) -> dict[str, str]:
    def _classified_result(*, source: str, vehicle_class: str) -> dict[str, str]:
        if vehicle_class == "light_motorcycle":
            return {
                "vehicle_class": "light_motorcycle",
                "vehicle_class_display": "轻便二轮摩托车",
                "license_category_code": "M22",
                "license_category_label": "M22轻便二轮摩托车",
                "plate_color_label": "蓝",
                "plate_type_label": "08-轻便摩托车号牌",
                "vehicle_class_source": source,
            }
        return {
            "vehicle_class": "ordinary_motorcycle",
            "vehicle_class_display": "普通二轮摩托车",
            "license_category_code": "M21",
            "license_category_label": "M21普通二轮摩托车",
            "plate_color_label": "黄",
            "plate_type_label": "07-两、三轮摩托车号牌",
            "vehicle_class_source": source,
        }

    normalized_license_code = _normalized_text(license_category_code).upper()
    if "M22" in normalized_license_code:
        return _classified_result(source="license_category_code", vehicle_class="light_motorcycle")
    if "M21" in normalized_license_code:
        return _classified_result(source="license_category_code", vehicle_class="ordinary_motorcycle")

    for source, raw_value in (
        ("license_category_text", license_category_text),
        ("vehicle_type_tax", vehicle_type_tax),
        ("vehicle_model", vehicle_model),
    ):
        normalized = _normalized_text(raw_value)
        if not normalized:
            continue
        compact = normalized.replace(" ", "").upper()
        if "M22" in compact or "轻便" in normalized:
            return _classified_result(source=source, vehicle_class="light_motorcycle")
        if "M21" in compact or "普通二轮" in normalized or "普通摩托" in normalized:
            return _classified_result(source=source, vehicle_class="ordinary_motorcycle")
        if any(token in normalized for token in ("二轮摩托车", "两轮摩托车", "三轮摩托车", "侧三轮摩托车", "摩托车")):
            return _classified_result(source=source, vehicle_class="ordinary_motorcycle")

    return {
        "vehicle_class": "unknown",
        "vehicle_class_display": "",
        "license_category_code": "",
        "license_category_label": "",
        "plate_color_label": "",
        "plate_type_label": "",
        "vehicle_class_source": "",
    }


def _find_existing_file(data_dir: Path, candidates: tuple[str, ...]) -> Path | None:
    for candidate in candidates:
        candidate_path = data_dir / candidate
        if candidate_path.exists():
            return candidate_path.resolve()
    return None


def _load_json_file(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _load_motorcycle_draft_vehicle_profile(data_dir: Path) -> tuple[dict[str, Any], str | None]:
    for candidate in ("vehicle_profile.json", "draft_vehicle_profile.json", "draft_inputs.json"):
        candidate_path = data_dir / candidate
        if not candidate_path.exists():
            continue
        payload = _load_json_file(candidate_path)
        if not payload:
            continue
        if isinstance(payload.get("vehicle_profile"), dict):
            return dict(payload["vehicle_profile"]), str(candidate_path.resolve())
        return dict(payload), str(candidate_path.resolve())
    return {}, None


def _resolve_motorcycle_draft_inputs(data_dir: Path) -> dict[str, Any]:
    resolved_data_dir = data_dir.resolve()
    id_card_front_path = _find_existing_file(
        resolved_data_dir,
        ("身份证人像.jpg", "身份证正面.jpg", "身份证.jpg"),
    )
    vehicle_license_path = _find_existing_file(
        resolved_data_dir,
        ("行驶证.jpg", "行驶证主页.jpg"),
    )
    vehicle_certificate_path = _find_existing_file(
        resolved_data_dir,
        ("合格证.jpg", "机动车合格证.jpg"),
    )
    vehicle_profile, profile_path = _load_motorcycle_draft_vehicle_profile(resolved_data_dir)

    if vehicle_certificate_path is not None and vehicle_license_path is None:
        vehicle_doc_type = "vehicle_certificate"
        vehicle_path = vehicle_certificate_path
    elif vehicle_license_path is not None and vehicle_certificate_path is None:
        vehicle_doc_type = "vehicle_license"
        vehicle_path = vehicle_license_path
    elif vehicle_license_path is not None and vehicle_certificate_path is not None:
        # Prefer the existing registered-vehicle path when both documents are present.
        vehicle_doc_type = "vehicle_license"
        vehicle_path = vehicle_license_path
    else:
        vehicle_doc_type = None
        vehicle_path = None

    missing_files: list[str] = []
    if id_card_front_path is None:
        missing_files.append("身份证人像.jpg")
    if vehicle_path is None:
        missing_files.append("行驶证.jpg / 行驶证主页.jpg / 合格证.jpg")

    return {
        "data_dir": str(resolved_data_dir),
        "id_card_front_path": id_card_front_path,
        "vehicle_path": vehicle_path,
        "vehicle_doc_type": vehicle_doc_type,
        "vehicle_profile": vehicle_profile,
        "vehicle_profile_path": profile_path,
        "missing_files": missing_files,
    }


def _normalize_motorcycle_vehicle_profile(
    *,
    vehicle_doc_type: str,
    vehicle_profile: dict[str, Any] | None,
    key_fields: dict[str, Any] | None,
) -> dict[str, Any]:
    profile = dict(vehicle_profile or {})
    stage_fields = dict(key_fields or {})
    normalized: dict[str, Any] = {
        "vehicle_doc_type": vehicle_doc_type,
        "registration_state": "registered" if vehicle_doc_type == "vehicle_license" else "unregistered",
        "vehicle_model": str(profile.get("vehicle_model") or stage_fields.get("vehicle_model") or "").strip(),
        "vin": str(profile.get("vin") or stage_fields.get("vin") or "").strip(),
        "engine_number": str(profile.get("engine_number") or stage_fields.get("engine_no") or "").strip(),
        "fuel_type": str(profile.get("fuel_type") or profile.get("fuel_type_display") or "").strip(),
        "max_design_speed": str(profile.get("max_design_speed") or stage_fields.get("max_design_speed") or "").strip(),
        "curb_weight": str(profile.get("curb_weight") or stage_fields.get("vehicle_unladen_mass") or "").strip(),
        "register_date": str(profile.get("register_date") or stage_fields.get("register_date") or "").strip(),
        "transfer_date": str(profile.get("transfer_date") or stage_fields.get("transfer_date") or "").strip(),
        "manufacture_date": str(profile.get("manufacture_date") or "").strip(),
        "plate_number": str(profile.get("plate_number") or stage_fields.get("plate_no") or "").strip(),
    }
    normalized["has_plate"] = bool(normalized["plate_number"]) and vehicle_doc_type != "vehicle_certificate"
    if vehicle_doc_type == "vehicle_certificate":
        normalized["plate_number"] = ""
        normalized["has_plate"] = False

    motorcycle_classification = _classify_motorcycle_license_category(
        license_category_code=str(
            stage_fields.get("license_category")
            or stage_fields.get("vehicle_type_tax")
            or profile.get("license_category_code")
            or ""
        ).strip(),
        license_category_text=str(
            stage_fields.get("license_category")
            or stage_fields.get("vehicle_type_tax")
            or profile.get("license_category_display")
            or profile.get("vehicle_class_display")
            or ""
        ).strip(),
        vehicle_type_tax=str(stage_fields.get("vehicle_type_tax") or "").strip(),
        vehicle_model=str(normalized.get("vehicle_model") or "").strip(),
    )
    normalized.update(motorcycle_classification)
    return normalized


def _motorcycle_vehicle_fields_need_jingyou_fill(key_fields: dict[str, Any] | None) -> bool:
    fields = dict(key_fields or {})
    required_field_names = (
        "vehicle_unladen_mass",
        "approved_passengers_capacity",
        "approved_load",
        "displacement",
        "power",
    )
    return any(not str(fields.get(field_name) or "").strip() for field_name in required_field_names)


def _build_bpic_vehicle_identity_baseline(vehicle_profile: dict[str, Any] | None) -> dict[str, Any]:
    profile = dict(vehicle_profile or {})
    registration_state = str(profile.get("registration_state") or "").strip() or "registered"
    baseline_fields: dict[str, str] = {
        "vin": str(profile.get("vin") or "").strip(),
        "engine_number": str(profile.get("engine_number") or "").strip(),
    }
    plate_number = str(profile.get("plate_number") or "").strip()
    if registration_state != "unregistered" and plate_number:
        baseline_fields["plate_number"] = plate_number

    return {
        "registration_state": registration_state,
        "source": "vehicle_profile_or_ocr",
        "fields": baseline_fields,
    }


def _capture_bpic_vehicle_identity_fields(page: Page) -> dict[str, str]:
    captured: dict[str, str] = {}
    for field_name, config in BPIC_VEHICLE_IDENTITY_FIELD_CONFIG.items():
        captured[field_name] = str(_locator_input_value(page, str(config["selector"])) or "").strip()
    return captured


def _validate_bpic_vehicle_identity_before_calculation(
    page: Page,
    *,
    vehicle_identity_baseline: dict[str, Any] | None,
) -> dict[str, Any]:
    baseline = dict(vehicle_identity_baseline or {})
    baseline_fields = baseline.get("fields")
    normalized_baseline_fields = (
        {key: str(value or "").strip() for key, value in baseline_fields.items()}
        if isinstance(baseline_fields, dict)
        else {}
    )
    if not normalized_baseline_fields:
        return {
            "attempted": False,
            "validated": False,
            "blocked": False,
            "reason": "baseline_unavailable",
            "baseline": baseline,
            "site_fields_before": {},
            "site_fields_after": {},
            "fields": {},
            "mismatch_fields_before": [],
            "corrected_fields": [],
            "blocked_fields": [],
            "skipped_fields": [],
        }

    site_fields_before = _capture_bpic_vehicle_identity_fields(page)
    fields_result: dict[str, Any] = {}
    mismatch_fields_before: list[str] = []
    corrected_fields: list[str] = []
    blocked_fields: list[str] = []
    skipped_fields: list[str] = []
    overwrite_attempted = False

    for field_name, raw_baseline_value in normalized_baseline_fields.items():
        config = BPIC_VEHICLE_IDENTITY_FIELD_CONFIG.get(field_name)
        if not isinstance(config, dict):
            skipped_fields.append(field_name)
            continue
        baseline_value = str(raw_baseline_value or "").strip()
        if not baseline_value:
            skipped_fields.append(field_name)
            continue
        site_value_before = str(site_fields_before.get(field_name) or "").strip()
        normalized_baseline = _normalize_bpic_vehicle_identity_value(field_name, baseline_value)
        normalized_before = _normalize_bpic_vehicle_identity_value(field_name, site_value_before)
        before_match = bool(normalized_baseline) and normalized_baseline == normalized_before
        field_result = {
            "label": str(config["label"]),
            "required": bool(config.get("required")),
            "baseline_value": baseline_value,
            "site_value_before": site_value_before,
            "normalized_baseline": normalized_baseline,
            "normalized_before": normalized_before,
            "before_match": before_match,
            "overwrite_attempted": False,
            "overwrite_applied": False,
        }
        if not before_match:
            mismatch_fields_before.append(field_name)
            overwrite_attempted = True
            field_result["overwrite_attempted"] = True
            field_result["overwrite_applied"] = _set_input_value(page, str(config["selector"]), baseline_value)
        fields_result[field_name] = field_result

    site_fields_after = (
        _capture_bpic_vehicle_identity_fields(page) if overwrite_attempted else dict(site_fields_before)
    )

    for field_name, field_result in fields_result.items():
        site_value_after = str(site_fields_after.get(field_name) or "").strip()
        normalized_after = _normalize_bpic_vehicle_identity_value(field_name, site_value_after)
        after_match = bool(field_result["normalized_baseline"]) and field_result["normalized_baseline"] == normalized_after
        field_result["site_value_after"] = site_value_after
        field_result["normalized_after"] = normalized_after
        field_result["after_match"] = after_match
        if field_result["before_match"]:
            field_result["final_status"] = "matched"
        elif after_match:
            field_result["final_status"] = "corrected"
            corrected_fields.append(field_name)
        else:
            field_result["final_status"] = "mismatch"
            if field_result["required"]:
                blocked_fields.append(field_name)

    if blocked_fields:
        reason = "critical_field_mismatch_after_overwrite"
    elif mismatch_fields_before:
        reason = "auto_corrected"
    else:
        reason = "matched_without_changes"

    return {
        "attempted": True,
        "validated": True,
        "blocked": bool(blocked_fields),
        "reason": reason,
        "baseline": baseline,
        "site_fields_before": site_fields_before,
        "site_fields_after": site_fields_after,
        "fields": fields_result,
        "mismatch_fields_before": mismatch_fields_before,
        "corrected_fields": corrected_fields,
        "blocked_fields": blocked_fields,
        "skipped_fields": skipped_fields,
    }


def _missing_bpic_motorcycle_materials(received_materials: list[str] | None) -> list[str]:
    normalized_materials = {str(item).strip() for item in (received_materials or []) if str(item).strip()}
    missing: list[str] = []
    if "id_card" not in normalized_materials:
        missing.append("id_card")
    if not any(material in normalized_materials for material in BPIC_ACCEPTED_VEHICLE_MATERIALS):
        missing.append("vehicle_license|vehicle_certificate")
    return missing


def _click_first_visible_button(
    root: Any,
    *,
    labels: tuple[str, ...],
    selector: str = "button, a, input[type='button']",
    exact_match: bool = False,
) -> dict[str, Any]:
    locator = root.locator(selector)
    try:
        count = locator.count()
    except PlaywrightError as exc:
        return {"ok": False, "reason": "count_failed", "detail": str(exc)}
    for index in range(count):
        candidate = locator.nth(index)
        try:
            visible = candidate.is_visible()
        except PlaywrightError:
            continue
        if not visible:
            continue
        text = ""
        try:
            text = _normalized_text(candidate.inner_text())
        except PlaywrightError:
            text = ""
        if not text:
            for attr in ("value", "aria-label", "title", "alt"):
                try:
                    attr_value = _normalized_text(candidate.get_attribute(attr) or "")
                except PlaywrightError:
                    attr_value = ""
                if attr_value:
                    text = attr_value
                    break
        if labels and exact_match and not any(label == text for label in labels):
            continue
        if labels and not exact_match and not any(label in text for label in labels):
            continue
        try:
            candidate.click()
        except PlaywrightError as exc:
            return {"ok": False, "reason": "click_failed", "detail": str(exc), "label": text}
        return {"ok": True, "label": text}
    return {"ok": False, "reason": "button_not_found", "labels": list(labels)}


def _apply_bpic_jingyou_vehicle_model(
    page: Page,
    *,
    vehicle_model: str,
    output_dir: Path,
    stage_name: str,
) -> dict[str, Any]:
    target_model = _normalized_text(vehicle_model)
    if not target_model:
        return {"ok": False, "reason": "missing_vehicle_model"}

    button_selector = "button[ng-click='searchCarModel()']"
    button = page.locator(button_selector)
    if button.count() <= 0:
        return {"ok": False, "reason": "jingyou_button_not_found", "selector": button_selector}

    try:
        button.first.click()
    except PlaywrightError as exc:
        return {"ok": False, "reason": "jingyou_button_click_failed", "detail": str(exc), "selector": button_selector}

    page.wait_for_timeout(1500)
    modal_selector = ".modal-dialog:visible, .modal:visible, [role='dialog']:visible"
    modal = page.locator(modal_selector).first
    try:
        if modal.count() <= 0:
            return {"ok": False, "reason": "jingyou_modal_not_found", "selector": modal_selector}
    except PlaywrightError as exc:
        return {"ok": False, "reason": "jingyou_modal_check_failed", "detail": str(exc), "selector": modal_selector}

    modal_screenshot_path = output_dir / f"{stage_name}_jingyou_modal.png"
    modal_html_path = output_dir / f"{stage_name}_jingyou_modal.html"
    try:
        modal.screenshot(path=str(modal_screenshot_path))
    except PlaywrightError:
        pass
    try:
        modal_html_path.write_text(modal.inner_html(), encoding="utf-8")
    except (OSError, PlaywrightError):
        pass

    search_attempts = (
        {
            "field_name": "model_name",
            "selectors": (
                "input[ng-model='queryModels.modelName']",
                "input[placeholder*='车型名称']",
                "input[ng-model*='model']",
            ),
        },
        {
            "field_name": "model_code",
            "selectors": (
                "input[ng-model='queryModels.carKind']",
                "input[placeholder*='车型代码']",
                "input[ng-model*='carKind']",
            ),
        },
    )
    attempt_results: list[dict[str, Any]] = []
    for attempt in search_attempts:
        for reset_selector in (
            "input[ng-model='queryModels.modelName']",
            "input[ng-model='queryModels.carKind']",
            "input[ng-model='queryModels.searchCode']",
            "input[ng-model='queryModels.factory']",
        ):
            reset_field = modal.locator(reset_selector)
            try:
                if reset_field.count() > 0 and reset_field.first.is_visible():
                    reset_field.first.fill("")
            except PlaywrightError:
                continue

        filled_selector: str | None = None
        for selector in attempt["selectors"]:
            field = modal.locator(selector)
            try:
                if field.count() <= 0 or not field.first.is_visible():
                    continue
                field.first.click()
                field.first.fill("")
                field.first.fill(target_model)
                filled_selector = selector
                break
            except PlaywrightError:
                continue
        if filled_selector is None:
            attempt_results.append(
                {
                    "field_name": attempt["field_name"],
                    "ok": False,
                    "reason": "input_not_found",
                    "selector_candidates": list(attempt["selectors"]),
                }
            )
            continue

        page.wait_for_timeout(1000)
        query_result = _click_first_visible_button(
            modal,
            labels=("查询", "搜索", "检索"),
        )
        if not query_result.get("ok"):
            attempt_results.append(
                {
                    "field_name": attempt["field_name"],
                    "ok": False,
                    "reason": "query_button_not_found",
                    "filled_selector": filled_selector,
                    "query_result": query_result,
                }
            )
            continue

        page.wait_for_timeout(3500)
        post_query_html_path = output_dir / f"{stage_name}_jingyou_{attempt['field_name']}_post_query.html"
        post_query_screenshot_path = output_dir / f"{stage_name}_jingyou_{attempt['field_name']}_post_query.png"
        try:
            modal.screenshot(path=str(post_query_screenshot_path))
        except PlaywrightError:
            pass
        try:
            post_query_html_path.write_text(modal.inner_html(), encoding="utf-8")
        except (OSError, PlaywrightError):
            pass
        try:
            model_match = modal.get_by_text(target_model, exact=False)
            if model_match.count() > 0 and model_match.first.is_visible():
                model_match.first.click()
                page.wait_for_timeout(500)
        except PlaywrightError:
            pass

        apply_result = _click_first_visible_button(
            modal,
            labels=("应用", "确定", "确认"),
        )
        applied_value = _locator_input_value(page, "#brandName")
        attempt_payload = {
            "field_name": attempt["field_name"],
            "filled_selector": filled_selector,
            "query_result": query_result,
            "apply_result": apply_result,
            "applied_value": applied_value,
            "post_query_html_path": str(post_query_html_path),
            "post_query_screenshot_path": str(post_query_screenshot_path),
        }
        if apply_result.get("ok") and _normalized_text(applied_value):
            return {
                "ok": True,
                "field_name": attempt["field_name"],
                "filled_selector": filled_selector,
                "query_result": query_result,
                "apply_result": apply_result,
                "applied_value": applied_value,
                "attempt_results": attempt_results + [attempt_payload],
                "modal_html_path": str(modal_html_path),
                "modal_screenshot_path": str(modal_screenshot_path),
            }
        attempt_results.append(
            {
                **attempt_payload,
                "ok": False,
                "reason": "apply_not_completed",
            }
        )

    return {
        "ok": False,
        "reason": "jingyou_apply_button_not_found",
        "attempt_results": attempt_results,
        "modal_html_path": str(modal_html_path),
        "modal_screenshot_path": str(modal_screenshot_path),
    }


def _extract_control_label(control: Any) -> str | None:
    try:
        label = control.evaluate(
            """
            (el) => {
              const clean = (value) => (value || '').replace(/\\s+/g, ' ').trim();
              const parentText = () => {
                const parent = el.parentElement;
                if (!parent) return null;
                const text = clean(parent.textContent);
                return text || null;
              };
              if (el.id && typeof CSS !== 'undefined' && CSS.escape) {
                const explicit = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                if (explicit) {
                  const text = clean(explicit.textContent);
                  if (text) return text;
                }
              }
              let cursor = el;
              for (let depth = 0; cursor && depth < 8; depth += 1) {
                const previous = cursor.previousElementSibling;
                if (previous && previous.tagName === 'LABEL') {
                  const text = clean(previous.textContent);
                  if (text) return text;
                }
                const parent = cursor.parentElement;
                if (!parent) break;
                const parentPrevious = parent.previousElementSibling;
                if (parentPrevious && parentPrevious.tagName === 'LABEL') {
                  const text = clean(parentPrevious.textContent);
                  if (text) return text;
                }
                cursor = parent;
              }
              if (el.type === 'checkbox' || el.type === 'radio') {
                return parentText();
              }
              const placeholder = clean(el.getAttribute('placeholder'));
              return placeholder || null;
            }
            """
        )
    except PlaywrightError:
        return None
    return label if isinstance(label, str) and label else None


def _extract_control_section(control: Any) -> str | None:
    try:
        section = control.evaluate(
            """
            (el) => {
              const clean = (value) => (value || '').replace(/\\s+/g, ' ').trim();
              const section = el.closest('section');
              if (section) {
                const heading = section.querySelector('h3, h4');
                if (heading) {
                  const text = clean(heading.textContent);
                  if (text) return text;
                }
              }
              const panel = el.closest('.panel');
              if (panel) {
                const heading = panel.querySelector('.panel-heading h3, .panel-heading h4');
                if (heading) {
                  const text = clean(heading.textContent);
                  if (text) return text;
                }
              }
              return null;
            }
            """
        )
    except PlaywrightError:
        return None
    return section if isinstance(section, str) and section else None


def _extract_control_snapshot(control: Any) -> dict[str, Any] | None:
    try:
        if not control.is_visible():
            return None
    except PlaywrightError:
        return None

    tag_name = ""
    try:
        tag_name = str(control.evaluate("(el) => el.tagName.toLowerCase()"))
    except PlaywrightError:
        return None

    field_type = tag_name
    if tag_name == "input":
        field_type = control.get_attribute("type") or "text"

    options: list[str] = []
    current_value: str | bool | None
    checked: bool | None = None
    if tag_name == "select":
        for option in control.query_selector_all("option"):
            try:
                text = (option.inner_text() or "").strip()
            except PlaywrightError:
                continue
            if text:
                options.append(text)
        try:
            current_value = control.evaluate(
                """
                (el) => {
                  const option = el.options[el.selectedIndex];
                  return option ? (option.textContent || '').replace(/\\s+/g, ' ').trim() : null;
                }
                """
            )
        except PlaywrightError:
            current_value = None
    elif field_type in {"checkbox", "radio"}:
        try:
            checked = control.is_checked()
        except PlaywrightError:
            checked = None
        current_value = checked
    else:
        try:
            current_value = control.input_value()
        except PlaywrightError:
            current_value = control.get_attribute("value")

    try:
        disabled = not control.is_enabled()
    except PlaywrightError:
        disabled = None

    try:
        readonly = bool(control.evaluate("(el) => !!el.readOnly"))
    except PlaywrightError:
        readonly = None

    label = _extract_control_label(control)
    if not label:
        return None

    section = _extract_control_section(control)
    snapshot = {
        "section": section,
        "label": label,
        "tag_name": tag_name,
        "field_type": field_type,
        "id": control.get_attribute("id"),
        "name": control.get_attribute("name"),
        "ng_model": control.get_attribute("ng-model"),
        "base_code": control.get_attribute("base-code"),
        "placeholder": control.get_attribute("placeholder"),
        "required": control.get_attribute("required") is not None,
        "disabled": disabled,
        "readonly": readonly,
        "checked": checked,
        "current_value": current_value,
        "options": options,
    }
    return snapshot


def _collect_visible_field_catalog(page: Page) -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    seen_keys: set[tuple[str | None, str, str]] = set()
    for selector in ("select", "input", "textarea"):
        for control in page.query_selector_all(selector):
            snapshot = _extract_control_snapshot(control)
            if snapshot is None:
                continue
            key = (
                snapshot.get("ng_model"),
                str(snapshot.get("label") or ""),
                str(snapshot.get("field_type") or ""),
            )
            if key in seen_keys:
                continue
            seen_keys.add(key)
            fields.append(snapshot)
    fields.sort(
        key=lambda item: (
            str(item.get("section") or ""),
            str(item.get("label") or ""),
            str(item.get("ng_model") or ""),
        )
    )
    return fields


def _capture_bpic_reference_page(
    page: Page,
    *,
    output_dir: Path,
    stage_name: str,
) -> dict[str, Any]:
    screenshot_path = output_dir / f"{stage_name}.png"
    html_path = output_dir / f"{stage_name}.html"
    fields_path = output_dir / f"{stage_name}-fields.json"
    page.screenshot(path=str(screenshot_path), full_page=True)
    html_path.write_text(page.content(), encoding="utf-8")
    fields = _collect_visible_field_catalog(page)
    fields_path.write_text(json.dumps(fields, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "stage": stage_name,
        "page_url": page.url,
        "page_title": page.title(),
        "screenshot_path": str(screenshot_path),
        "html_path": str(html_path),
        "field_catalog_path": str(fields_path),
        "field_count": len(fields),
    }


def _find_visible_controls_by_label(
    page: Page,
    *,
    label_text: str,
    section_text: str | None = None,
    field_types: tuple[str, ...] | None = None,
) -> list[tuple[Any, dict[str, Any]]]:
    matches: list[tuple[Any, dict[str, Any]]] = []
    wanted_label = _normalized_text(label_text)
    wanted_section = _normalized_text(section_text)
    for selector in ("select", "input", "textarea"):
        for control in page.query_selector_all(selector):
            snapshot = _extract_control_snapshot(control)
            if snapshot is None:
                continue
            snapshot_label = _normalized_text(str(snapshot.get("label") or ""))
            if wanted_label and wanted_label not in snapshot_label:
                continue
            if wanted_section:
                snapshot_section = _normalized_text(str(snapshot.get("section") or ""))
                if wanted_section not in snapshot_section:
                    continue
            field_type = str(snapshot.get("field_type") or "")
            if field_types is not None and field_type not in field_types:
                continue
            matches.append((control, snapshot))
    return matches


def _select_control_option_by_visible_label(
    page: Page,
    *,
    label_text: str,
    option_text: str,
    section_text: str | None = None,
    wait_ms: int = 1200,
) -> dict[str, Any]:
    wanted_option = _normalized_text(option_text)
    for control, snapshot in _find_visible_controls_by_label(
        page,
        label_text=label_text,
        section_text=section_text,
        field_types=("select",),
    ):
        options = snapshot.get("options")
        if not isinstance(options, list):
            continue
        exact_match = next((item for item in options if _normalized_text(str(item)) == wanted_option), None)
        contains_match = exact_match or next(
            (item for item in options if wanted_option and wanted_option in _normalized_text(str(item))),
            None,
        )
        if not contains_match:
            continue
        try:
            control.select_option(label=str(contains_match))
        except PlaywrightError as exc:
            return {"ok": False, "reason": "select_failed", "detail": str(exc), "snapshot": snapshot}
        page.wait_for_timeout(wait_ms)
        return {"ok": True, "selected": str(contains_match), "snapshot": snapshot}
    return {"ok": False, "reason": "control_not_found", "label_text": label_text, "option_text": option_text}


def _set_control_value_by_visible_label(
    page: Page,
    *,
    label_text: str,
    value: str,
    section_text: str | None = None,
    wait_ms: int = 800,
) -> dict[str, Any]:
    wanted_value = str(value)
    for control, snapshot in _find_visible_controls_by_label(
        page,
        label_text=label_text,
        section_text=section_text,
        field_types=("text", "number", "textarea"),
    ):
        try:
            control.scroll_into_view_if_needed()
        except PlaywrightError:
            pass
        try:
            control.fill(wanted_value)
        except PlaywrightError:
            try:
                control.click(force=True)
                control.fill(wanted_value)
            except PlaywrightError as exc:
                return {"ok": False, "reason": "fill_failed", "detail": str(exc), "snapshot": snapshot}
        page.wait_for_timeout(wait_ms)
        return {"ok": True, "value": wanted_value, "snapshot": snapshot}
    return {"ok": False, "reason": "control_not_found", "label_text": label_text, "value": wanted_value}


def _current_control_value_by_visible_label(
    page: Page,
    *,
    label_text: str,
    section_text: str | None = None,
) -> str | None:
    matches = _find_visible_controls_by_label(
        page,
        label_text=label_text,
        section_text=section_text,
        field_types=("select", "text", "number", "textarea"),
    )
    if not matches:
        return None
    snapshot = matches[0][1]
    value = snapshot.get("current_value")
    if value is None:
        return None
    resolved = str(value).strip()
    return resolved or None


def _locator_input_value(page: Page, selector: str) -> str | None:
    locator = page.locator(selector)
    if locator.count() <= 0:
        return None
    try:
        value = locator.first.input_value()
    except PlaywrightError:
        value = locator.first.get_attribute("value")
    if value is None:
        return None
    resolved = str(value).strip()
    return resolved or None


def _locator_checked(page: Page, selector: str) -> bool | None:
    locator = page.locator(selector)
    if locator.count() <= 0:
        return None
    try:
        return locator.first.is_checked()
    except PlaywrightError:
        return None


def _locator_selected_text(page: Page, selector: str) -> str | None:
    locator = page.locator(selector)
    if locator.count() <= 0:
        return None
    return _selected_option_text(locator.first)


def _collect_visible_warning_lines(page: Page) -> list[str]:
    body_text = _page_text_sample(page, limit=6000)
    warnings: list[str] = []
    for line in body_text.splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        if any(token in candidate for token in ("不能为空", "已存在", "不允许", "不能", "提示", "失败", "错误")):
            if candidate not in warnings:
                warnings.append(candidate)
    return warnings[:20]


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


def _crop_non_white_region_from_image(
    *,
    source_image_path: Path,
    target_image_path: Path,
    padding: int = 8,
) -> bool:
    if not source_image_path.exists():
        return False
    image = Image.open(source_image_path).convert("RGB")
    background = Image.new("RGB", image.size, "white")
    diff = ImageChops.difference(image, background)
    bbox = diff.getbbox()
    if bbox is None:
        return False
    left = max(0, bbox[0] - padding)
    top = max(0, bbox[1] - padding)
    right = min(image.width, bbox[2] + padding)
    bottom = min(image.height, bbox[3] + padding)
    cropped = image.crop((left, top, right, bottom))
    if cropped.width <= 0 or cropped.height <= 0:
        return False
    target_image_path.parent.mkdir(parents=True, exist_ok=True)
    cropped.save(target_image_path)
    return True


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
    accident_products_path: Path | None = None
    diagnostics_dir: Path | None = None
    base_url: str | None = None
    bootstrap_url: str | None = None
    username: str | None = None
    password: str | None = None
    default_accident_insurance_amount: int = 200

    carrier_code: str = "bpic_motor"

    @classmethod
    def from_settings(cls, settings: AppSettings) -> "BpicMotorAdapter":
        return cls(
            browser_profile_dir=settings.resolved_bpic_browser_profile_dir,
            storage_state_path=settings.resolved_bpic_storage_state_path,
            accident_products_path=settings.resolved_bpic_accident_products_path,
            diagnostics_dir=settings.resolved_bpic_diagnostics_dir,
            base_url=getattr(settings, "bpic_base_url", None) or "https://biz.bpic.com.cn/motor/pspcc/app/#/",
            bootstrap_url=getattr(settings, "bpic_bootstrap_url", None) or "http://eservice.ciitc.com.cn/ePolicy/download",
            username=getattr(settings, "bpic_username", None),
            password=getattr(settings, "bpic_password", None),
            default_accident_insurance_amount=int(getattr(settings, "default_accident_insurance_amount", 200) or 200),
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
        headless: bool = True,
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
            headless=headless,
        )

        page_screenshot_path = self.diagnostics_dir / "login-page.png"
        page_html_path = self.diagnostics_dir / "login-page.html"
        qr_image_path = self.diagnostics_dir / "login-qr.png"
        qr_share_image_path = self.diagnostics_dir / "login-qr-share.png"
        bootstrap_state_path = self.diagnostics_dir / "login-bootstrap-state.json"

        premium_calculation: dict[str, Any] | None = None
        with sync_playwright() as playwright:
            context = playwright.firefox.launch_persistent_context(
                user_data_dir=str(self.browser_profile_dir),
                headless=headless,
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
                    shared_account_confirmation = _handle_shared_account_modal(page)
                    if shared_account_confirmation is not None:
                        report("shared_account_confirmed", **shared_account_confirmation)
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
        debug_dump_prefix = self.diagnostics_dir / "manual-login-dump"

        def capture_debug_dump(*, page: Page, dump_index: int) -> dict[str, str]:
            screenshot_path = debug_dump_prefix.with_name(f"{debug_dump_prefix.name}-{dump_index}.png")
            html_path = debug_dump_prefix.with_name(f"{debug_dump_prefix.name}-{dump_index}.html")
            page.screenshot(path=str(screenshot_path), full_page=True)
            html_path.write_text(page.content(), encoding="utf-8")
            return {
                "screenshot_path": str(screenshot_path),
                "html_path": str(html_path),
            }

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
                dump_index = 0
                while True:
                    command = input("完成登录后直接按回车开始导出；如果当前需要我分析弹窗，请输入 dump 后回车。").strip().lower()
                    if command == "":
                        break
                    if command == "dump":
                        dump_index += 1
                        dump_paths = capture_debug_dump(page=page, dump_index=dump_index)
                        print(f"已保存当前页面截图: {dump_paths['screenshot_path']}")
                        print(f"已保存当前页面 HTML: {dump_paths['html_path']}")
                        continue
                    print("仅支持直接回车继续，或输入 dump 保存当前页面调试信息。")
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

    def export_field_catalog(
        self,
        *,
        scenarios: list[str] | None = None,
        headless: bool = True,
        output_path: Path | None = None,
    ) -> dict[str, Any]:
        missing = self.configuration_requirements()
        if missing:
            return {
                "status": "not_configured",
                "summary": "BPIC field catalog export requires browser paths and base URL first.",
                "missing_requirements": missing,
            }
        if self.diagnostics_dir is None:
            return {
                "status": "not_configured",
                "summary": "BPIC field catalog export requires diagnostics output directory.",
                "missing_requirements": ["bpic_diagnostics_dir"],
            }

        assert self.storage_state_path is not None
        assert self.diagnostics_dir is not None
        assert self.base_url is not None

        if not self.storage_state_path.exists():
            return {
                "status": "missing_storage_state",
                "summary": "BPIC field catalog export requires an existing storage_state file.",
                "missing_requirements": ["bpic_storage_state_path"],
            }

        resolved_scenarios = list(dict.fromkeys(scenarios or list(BPIC_FIELD_CATALOG_SCENARIOS)))
        unknown = [scenario for scenario in resolved_scenarios if scenario not in BPIC_FIELD_CATALOG_SCENARIOS]
        if unknown:
            return {
                "status": "unsupported_scenario",
                "summary": "BPIC field catalog export received unknown scenarios.",
                "unsupported_scenarios": unknown,
                "supported_scenarios": list(BPIC_FIELD_CATALOG_SCENARIOS),
            }

        field_catalog_dir = self.diagnostics_dir / "field_catalog"
        field_catalog_dir.mkdir(parents=True, exist_ok=True)
        resolved_output_path = (output_path or (field_catalog_dir / f"proposalnew-field-catalog-{_timestamp_label()}.json")).resolve()
        resolved_output_path.parent.mkdir(parents=True, exist_ok=True)
        snapshot_dir = resolved_output_path.parent / resolved_output_path.stem
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        target_url = _proposalnew_url(self.base_url)

        scenario_snapshots: list[dict[str, Any]] = []
        with sync_playwright() as playwright:
            browser = playwright.firefox.launch(headless=headless)
            try:
                for scenario in resolved_scenarios:
                    context = browser.new_context(
                        storage_state=str(self.storage_state_path),
                        viewport={"width": 1600, "height": 2200},
                    )
                    try:
                        page = context.new_page()
                        page.goto(target_url, wait_until="domcontentloaded", timeout=120000)
                        page.wait_for_timeout(8000)
                        steps = self._apply_field_catalog_scenario(page, scenario)
                        page.wait_for_timeout(1200)

                        html_path = snapshot_dir / f"{scenario}.html"
                        screenshot_path = snapshot_dir / f"{scenario}.png"
                        screenshot_path.parent.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(screenshot_path), full_page=True)
                        html_path.write_text(page.content(), encoding="utf-8")

                        scenario_snapshots.append(
                            {
                                "scenario": scenario,
                                "scenario_steps": steps,
                                "page_url": page.url,
                                "page_title": page.title(),
                                "page_state": _classify_page_state(
                                    title=page.title(),
                                    final_url=page.url,
                                    body_text_sample=_page_text_sample(page, limit=2000),
                                    has_login_prompt="账号" in _page_text_sample(page, limit=600),
                                    has_qr_prompt="扫码登录" in _page_text_sample(page, limit=600),
                                ),
                                "html_path": str(html_path),
                                "screenshot_path": str(screenshot_path),
                                "fields": _collect_visible_field_catalog(page),
                            }
                        )
                    finally:
                        context.close()
            finally:
                browser.close()

        payload = {
            "status": "completed",
            "summary": "BPIC proposal page field catalog exported.",
            "generated_at": datetime.now(HK_TZ).isoformat(),
            "carrier_code": self.carrier_code,
            "target_url": target_url,
            "storage_state_path": str(self.storage_state_path),
            "output_path": str(resolved_output_path),
            "scenarios": scenario_snapshots,
        }
        resolved_output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return payload

    def _apply_field_catalog_scenario(self, page: Page, scenario: str) -> list[dict[str, Any]]:
        steps: list[dict[str, Any]] = []
        if scenario == "default":
            return steps
        if scenario != "motorcycle_personal_agent":
            raise ValueError(f"Unsupported BPIC field catalog scenario: {scenario}")

        operations = (
            (
                "select",
                "select[ng-model='proposal.insuredObject.policyCar.mainCarKindBC']",
                "摩托车拖拉机",
                "切换顶层产品分类为摩托车拖拉机",
            ),
            (
                "select",
                "select[ng-model='proposal.saleInfo.businessCategories1']",
                "间接业务",
                "切换一级业务类别为间接业务",
            ),
            (
                "select",
                "select[ng-model='proposal.saleInfo.businessCategories2']",
                "个人代理",
                "切换二级业务类别为个人代理",
            ),
            (
                "select",
                "select[ng-model='proposal.insuredObject.policyCar.motorUsageTypeCode']",
                "8D-非营业个人",
                "切换使用性质为8D-非营业个人",
            ),
            (
                "select",
                "select[ng-model='proposal.insuredObject.policyCar.mainCarKindCode']",
                "M-摩托车",
                "切换车辆大类为M-摩托车",
            ),
            (
                "select",
                "select[ng-model='proposal.insuredObject.policyCar.motorTypeCode']",
                "M1-两轮摩托车",
                "切换车辆种类为M1-两轮摩托车",
            ),
        )

        for _, selector, label, description in operations:
            applied = _select_option_by_label(page, selector, label)
            steps.append(
                {
                    "action": "select_option",
                    "selector": selector,
                    "label": label,
                    "description": description,
                    "applied": applied,
                }
            )
        return steps

    def probe_motorcycle_prefill(
        self,
        *,
        data_dir: Path,
        headless: bool = True,
        upload_order: str = "vehicle_then_id",
    ) -> dict[str, Any]:
        missing = self.configuration_requirements()
        if missing:
            return {
                "status": "not_configured",
                "summary": "BPIC motorcycle prefill probe requires browser paths and base URL first.",
                "missing_requirements": missing,
            }
        if self.diagnostics_dir is None:
            return {
                "status": "not_configured",
                "summary": "BPIC motorcycle prefill probe requires diagnostics output directory.",
                "missing_requirements": ["bpic_diagnostics_dir"],
            }

        assert self.storage_state_path is not None
        assert self.diagnostics_dir is not None
        assert self.base_url is not None

        if not self.storage_state_path.exists():
            return {
                "status": "missing_storage_state",
                "summary": "BPIC motorcycle prefill probe requires an existing storage_state file.",
                "missing_requirements": ["bpic_storage_state_path"],
            }

        resolved_data_dir = Path(data_dir).resolve()
        vehicle_path = resolved_data_dir / "行驶证.jpg"
        id_card_front_path = resolved_data_dir / "身份证人像.jpg"
        missing_files = [str(path) for path in (vehicle_path, id_card_front_path) if not path.exists()]
        if missing_files:
            return {
                "status": "missing_files",
                "summary": "BPIC motorcycle prefill probe requires 行驶证.jpg and 身份证人像.jpg.",
                "missing_files": missing_files,
            }
        if upload_order not in {"vehicle_then_id", "id_then_vehicle"}:
            return {
                "status": "unsupported_upload_order",
                "summary": "BPIC motorcycle prefill probe received an unsupported upload order.",
                "supported_upload_orders": ["vehicle_then_id", "id_then_vehicle"],
            }

        target_url = _proposalnew_url(self.base_url)
        output_dir = (self.diagnostics_dir / "motorcycle_prefill_probe" / _timestamp_label()).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        dialogs: list[dict[str, Any]] = []

        with sync_playwright() as playwright:
            browser = playwright.firefox.launch(headless=headless)
            try:
                context = browser.new_context(
                    storage_state=str(self.storage_state_path),
                    viewport={"width": 1600, "height": 2200},
                )
                try:
                    page = context.new_page()
                    page.on(
                        "dialog",
                        lambda dialog: (
                            dialogs.append({"type": dialog.type, "message": dialog.message}),
                            dialog.dismiss(),
                        ),
                    )
                    page.goto(target_url, wait_until="domcontentloaded", timeout=120000)
                    page.wait_for_timeout(8000)
                    setup_steps = self._apply_field_catalog_scenario(page, "motorcycle_personal_agent")
                    page.wait_for_timeout(1200)

                    stages: list[dict[str, Any]] = []
                    stages.append(self._capture_motorcycle_prefill_stage(page, output_dir=output_dir, stage_name="baseline"))

                    if upload_order == "vehicle_then_id":
                        upload_steps = (
                            ("after_vehicle_upload", "#OCRVehicle", vehicle_path),
                            ("after_id_card_upload", "#OCRPolicyHolder", id_card_front_path),
                        )
                    else:
                        upload_steps = (
                            ("after_id_card_upload", "#OCRPolicyHolder", id_card_front_path),
                            ("after_vehicle_upload", "#OCRVehicle", vehicle_path),
                        )

                    for stage_name, selector, file_path in upload_steps:
                        page.locator(selector).set_input_files(str(file_path))
                        page.wait_for_timeout(8000)
                        stages.append(
                            self._capture_motorcycle_prefill_stage(
                                page,
                                output_dir=output_dir,
                                stage_name=stage_name,
                            )
                        )
                finally:
                    context.close()
            finally:
                browser.close()

        result_path = output_dir / "probe-result.json"
        payload = {
            "status": "completed",
            "summary": "BPIC motorcycle prefill probe completed.",
            "generated_at": datetime.now(HK_TZ).isoformat(),
            "carrier_code": self.carrier_code,
            "target_url": target_url,
            "data_dir": str(resolved_data_dir),
            "vehicle_path": str(vehicle_path),
            "id_card_front_path": str(id_card_front_path),
            "upload_order": upload_order,
            "setup_steps": setup_steps,
            "dialogs": dialogs,
            "stages": stages,
            "output_dir": str(output_dir),
            "result_path": str(result_path),
        }
        result_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return payload

    def _capture_motorcycle_prefill_stage(
        self,
        page: Page,
        *,
        output_dir: Path,
        stage_name: str,
    ) -> dict[str, Any]:
        screenshot_path = output_dir / f"{stage_name}.png"
        html_path = output_dir / f"{stage_name}.html"
        page.screenshot(path=str(screenshot_path), full_page=True)
        html_path.write_text(page.content(), encoding="utf-8")

        snapshot = {
            "stage": stage_name,
            "page_url": page.url,
            "page_title": page.title(),
            "screenshot_path": str(screenshot_path),
            "html_path": str(html_path),
            "warnings": _collect_visible_warning_lines(page),
            "key_fields": {
                "top_ci": _locator_checked(page, "input[ng-model='infoToView.CIFlag']"),
                "top_bi": _locator_checked(page, "input[ng-model='infoToView.BIFlag']"),
                "top_di": _locator_checked(page, "input[ng-model='infoToView.DIFlag']"),
                "plate_no": _locator_input_value(page, "#inputPlateNo"),
                "is_new_car": _locator_checked(page, "input[ng-model='proposal.insuredObject.policyCar.isNewCar']"),
                "plate_color": _locator_selected_text(page, "select[ng-model='proposal.insuredObject.policyCar.plateColorCode']"),
                "plate_type": _locator_selected_text(page, "select[ng-model='proposal.insuredObject.policyCar.plateType']"),
                "vin": _locator_input_value(page, "input[ng-model='proposal.insuredObject.policyCar.VIN']"),
                "engine_no": _locator_input_value(page, "input[ng-model='proposal.insuredObject.policyCar.engine']"),
                "vehicle_model": _locator_input_value(page, "#brandName"),
                "license_category": _locator_selected_text(
                    page,
                    "select[ng-model='proposal.insuredObject.policyCar.licenseCategory']",
                ),
                "usage_type": _locator_selected_text(page, "select[ng-model='proposal.insuredObject.policyCar.motorUsageTypeCode']"),
                "main_car_kind": _locator_selected_text(page, "select[ng-model='proposal.insuredObject.policyCar.mainCarKindCode']"),
                "motor_type": _locator_selected_text(page, "select[ng-model='proposal.insuredObject.policyCar.motorTypeCode']"),
                "policy_holder_name": _locator_input_value(page, "#policyHolder"),
                "policy_holder_id_type": _locator_selected_text(page, "select[ng-model='proposal.customer.policyHolder.identifyType']"),
                "policy_holder_id_number": _locator_input_value(page, "input[ng-model='proposal.customer.policyHolder.identifyNumber']"),
                "policy_holder_phone": _locator_input_value(page, "input[ng-model='proposal.customer.policyHolder.mobile']"),
                "policy_holder_postal_code": _locator_input_value(page, "input[ng-model='proposal.customer.policyHolder.postCode']"),
                "policy_holder_address": _locator_input_value(page, "input[ng-model='proposal.customer.policyHolder.address']"),
                "insured_name": _locator_input_value(page, "#insured"),
                "insured_relation": _locator_selected_text(page, "select[ng-model='proposal.customer.insured.carInsuredRelation']"),
                "insured_email": _locator_input_value(page, "input[ng-model='proposal.customer.insured.email']"),
                "car_owner_name": _locator_input_value(page, "input[ng-model='proposal.customer.carOwner.name']"),
                "vehicle_type_tax": _locator_selected_text(page, "select[ng-model='CI.tax.licenseCategory']"),
            },
        }
        return snapshot

    def _load_accident_product_catalog(self) -> dict[str, Any]:
        if self.accident_products_path is None:
            return {
                "default_amount": int(self.default_accident_insurance_amount or 200),
                "packages": [],
                "source_path": None,
                "loaded": False,
            }
        return _load_bpic_accident_product_catalog(
            self.accident_products_path,
            fallback_default_amount=int(self.default_accident_insurance_amount or 200),
        )

    def _apply_motorcycle_accident_package(
        self,
        page: Page,
        *,
        package: dict[str, Any],
        policy_province: str,
        policy_city: str,
        policy_county: str,
        dialogs: list[dict[str, Any]],
        output_dir: Path,
    ) -> list[dict[str, Any]]:
        steps: list[dict[str, Any]] = []
        checkbox_applied = _set_checkbox_state(page, "input[ng-model='products.insureTA']", checked=True)
        steps.append(
            {
                "action": "set_checkbox",
                "selector": "input[ng-model='products.insureTA']",
                "checked": True,
                "description": "勾选是否投保非车产品",
                "applied": checkbox_applied or bool(_locator_checked(page, "input[ng-model='products.insureTA']")),
            }
        )
        page.wait_for_timeout(1800)
        accident_row_selector = "select[ng-model='product.classCode']"
        row_count = page.locator(accident_row_selector).count()
        add_button_clicked = False
        if row_count <= 0:
            add_button = page.locator("button[ng-click*='addProduct']").first
            try:
                if add_button.is_visible():
                    add_button.click()
                    add_button_clicked = True
                    page.wait_for_timeout(1800)
            except PlaywrightError:
                add_button_clicked = False
            row_count = page.locator(accident_row_selector).count()
        steps.append(
            {
                "action": "ensure_accident_product_row",
                "description": "确保非车产品表格已渲染",
                "applied": row_count > 0,
                "result": {
                    "row_count": row_count,
                    "add_button_clicked": add_button_clicked,
                },
            }
        )

        delete_buttons = page.locator("button[ng-click*='delProduct']")
        delete_count = delete_buttons.count()
        removed_extra_rows = 0
        if delete_count > 1:
            for index in range(delete_count - 1, 0, -1):
                try:
                    delete_buttons.nth(index).click()
                    removed_extra_rows += 1
                    page.wait_for_timeout(800)
                except PlaywrightError:
                    continue
        if removed_extra_rows > 0:
            row_count = page.locator(accident_row_selector).count()
            steps.append(
                {
                    "action": "cleanup_accident_rows",
                    "description": "删除多余的非车产品空白行",
                    "applied": True,
                    "result": {
                        "removed_rows": removed_extra_rows,
                        "remaining_rows": row_count,
                    },
                }
            )

        tb_mode_selector = "select[ng-model='proposal.tbMode']"
        tb_mode_value = _current_selected_option_by_selector(page, tb_mode_selector)
        if not tb_mode_value:
            tb_mode_value = _select_first_nonempty_option(page, tb_mode_selector)
        steps.append(
            {
                "action": "select_option",
                "selector": tb_mode_selector,
                "description": "确认非车产品补贴模式",
                "applied": bool(tb_mode_value),
                "value": tb_mode_value,
            }
        )

        selection_results = (
            (
                "select[ng-model='product.classCode']",
                "险类",
                str(package.get("risk_type") or ""),
            ),
            (
                "select[ng-model='product.riskCode']",
                "险种",
                str(package.get("risk_name") or ""),
            ),
            (
                "select[ng-model='product.productKey']",
                "产品名称",
                str(package.get("product_name") or ""),
            ),
            (
                "select[ng-model='product.comboCode']",
                "方案",
                str(package.get("plan_name") or ""),
            ),
        )
        selection_step_results: list[dict[str, Any]] = []
        for selector, label_text, value in selection_results:
            result = _select_option_by_label_with_retry(page, selector, value) if value else {"ok": False, "reason": "empty_value", "options": []}
            selection_step_results.append(
                {
                    "action": "select_option",
                    "selector": selector,
                    "label": label_text,
                    "value": value,
                    "description": f"选择意外险{label_text}",
                    "applied": bool(result.get("ok")),
                    "available": result.get("options"),
                    "result": result,
                }
            )
        steps.extend(selection_step_results)
        quantity_value = str(_to_positive_int(package.get("quantity"), default=1) or 1)
        quantity_result = _select_option_by_label_with_retry(page, "select[ng-model='product.perunit']", quantity_value)
        steps.append(
            {
                "action": "select_option",
                "selector": "select[ng-model='product.perunit']",
                "label": "份数",
                "value": quantity_value,
                "description": "选择意外险份数",
                "applied": bool(quantity_result.get("ok")),
                "available": quantity_result.get("options"),
                "result": quantity_result,
            }
        )

        save_page, confirm_result = _open_bpic_accident_save_page(page, dialogs=dialogs)
        steps.append(
            {
                "action": "click_button",
                "selector": "button[ng-click*='confirmTA']",
                "description": "信息确认及暂存",
                "applied": bool(confirm_result.get("ok")),
                "result": confirm_result,
            }
        )
        save_page_result = _wait_for_bpic_saveall_page(save_page)
        steps.append(
            {
                "action": "wait_save_page",
                "description": "等待进入意外险暂存页",
                "applied": bool(save_page_result.get("ok")),
                "result": save_page_result,
            }
        )
        try:
            page_reference = _capture_bpic_reference_page(save_page, output_dir=output_dir, stage_name="saveall_before_save")
        except PlaywrightError as exc:
            page_reference = {"ok": False, "reason": "capture_failed", "detail": str(exc)}
        steps.append(
            {
                "action": "capture_reference_page",
                "description": "保存 saveAll 页面截图、HTML 和字段快照",
                "applied": bool(page_reference.get("html_path")),
                "result": page_reference,
            }
        )

        province_value = str(policy_province or "").strip()
        province_result = (
            _select_option_by_label_with_retry(save_page, "#addrprovince", province_value) if province_value else {"ok": False, "reason": "empty_value", "options": []}
        )
        steps.append(
            {
                "action": "select_option",
                "selector": "#addrprovince",
                "label": "投保人省",
                "value": province_value,
                "description": "在 saveAll 页面选择投保人省",
                "applied": bool(province_result.get("ok")),
                "available": province_result.get("options"),
                "result": province_result,
            }
        )

        city_value = str(policy_city or "").strip()
        city_wait_result = (
            _wait_for_select_option_label(save_page, "#addrcity", city_value) if city_value else {"ok": False, "reason": "empty_value", "options": []}
        )
        steps.append(
            {
                "action": "wait_select_options",
                "selector": "#addrcity",
                "label": "投保人市",
                "value": city_value,
                "description": "等待 saveAll 页面投保人市选项加载完成",
                "applied": bool(city_wait_result.get("ok")),
                "available": city_wait_result.get("options"),
                "result": city_wait_result,
            }
        )
        city_result = (
            _select_option_by_label_with_retry(save_page, "#addrcity", city_value) if city_wait_result.get("ok") and city_value else {"ok": False, "reason": "option_not_ready", "options": city_wait_result.get("options", [])}
        )
        steps.append(
            {
                "action": "select_option",
                "selector": "#addrcity",
                "label": "投保人市",
                "value": city_value,
                "description": "在 saveAll 页面选择投保人市",
                "applied": bool(city_result.get("ok")),
                "available": city_result.get("options"),
                "result": city_result,
            }
        )

        district_selector = "#district"
        district_value = str(policy_county or "").strip()
        district_locator = save_page.locator(district_selector)
        if district_locator.count() > 0 and district_value:
            district_wait_result = _wait_for_select_option_label(save_page, district_selector, district_value)
            steps.append(
                {
                    "action": "wait_select_options",
                    "selector": district_selector,
                    "label": "投保人区",
                    "value": district_value,
                    "description": "等待 saveAll 页面投保人区选项加载完成",
                    "applied": bool(district_wait_result.get("ok")),
                    "available": district_wait_result.get("options"),
                    "result": district_wait_result,
                }
            )
            district_result = (
                _select_option_by_label_with_retry(save_page, district_selector, district_value)
                if district_wait_result.get("ok")
                else {"ok": False, "reason": "option_not_ready", "options": district_wait_result.get("options", [])}
            )
            steps.append(
                {
                    "action": "select_option",
                    "selector": district_selector,
                    "label": "投保人区",
                    "value": district_value,
                    "description": "在 saveAll 页面选择投保人区",
                    "applied": bool(district_result.get("ok")),
                    "available": district_result.get("options"),
                    "result": district_result,
                }
            )
        else:
            steps.append(
                {
                    "action": "select_option",
                    "selector": district_selector,
                    "label": "投保人区",
                    "value": district_value,
                    "description": "尝试在 saveAll 页面选择投保人区",
                    "applied": False,
                    "result": {
                        "ok": False,
                        "reason": "selector_not_found" if district_locator.count() <= 0 else "empty_value",
                    },
                }
            )

        dialog_start_index = len(dialogs)
        save_result = False
        save_button = save_page.locator("#subb").first
        try:
            if save_button.is_visible():
                try:
                    with save_page.expect_navigation(wait_until="domcontentloaded", timeout=15000):
                        save_button.click()
                except PlaywrightTimeoutError:
                    save_button.click()
                save_result = True
                save_page.wait_for_timeout(1500)
        except PlaywrightError:
            save_result = False
        steps.append(
            {
                "action": "click_button",
                "selector": "#subb",
                "description": "点击 saveAll 页面底部暂存按钮",
                "applied": save_result,
            }
        )

        save_success_result = _wait_for_bpic_save_success(save_page, dialogs=dialogs, dialog_start_index=dialog_start_index)
        steps.append(
            {
                "action": "verify_save_success",
                "description": "确认页面提示暂存成功",
                "applied": bool(save_success_result.get("ok")),
                "result": save_success_result,
            }
        )
        try:
            after_save_reference = _capture_bpic_reference_page(save_page, output_dir=output_dir, stage_name="saveall_after_save")
        except PlaywrightError as exc:
            after_save_reference = {"ok": False, "reason": "capture_failed", "detail": str(exc)}
        steps.append(
            {
                "action": "capture_reference_page",
                "description": "保存 saveAll 暂存后页面截图、HTML 和字段快照",
                "applied": bool(after_save_reference.get("html_path")),
                "result": after_save_reference,
            }
        )
        if save_page is not page:
            try:
                save_page.close()
            except PlaywrightError:
                pass
            try:
                page.bring_to_front()
            except PlaywrightError:
                pass
            page.wait_for_timeout(1200)
        return steps

    def run_motorcycle_draft(
        self,
        *,
        data_dir: Path,
        headless: bool = True,
        department_name: str = BPIC_MOTORCYCLE_TEST_DEFAULTS["department_name"],
        agent_name: str = BPIC_MOTORCYCLE_TEST_DEFAULTS["agent_name"],
        handler_name: str = BPIC_MOTORCYCLE_TEST_DEFAULTS["handler_name"],
        policy_email: str | None = None,
        postal_code: str = BPIC_MOTORCYCLE_TEST_DEFAULTS["postal_code"],
        mobile: str | None = None,
        include_accident: bool = False,
        accident_amount: int | None = None,
        submit_underwriting: bool = False,
        fetch_payment_qr: bool = False,
    ) -> dict[str, Any]:
        missing = self.configuration_requirements()
        if missing:
            return {
                "status": "not_configured",
                "summary": "BPIC motorcycle draft automation requires browser paths and base URL first.",
                "missing_requirements": missing,
            }
        if self.diagnostics_dir is None:
            return {
                "status": "not_configured",
                "summary": "BPIC motorcycle draft automation requires diagnostics output directory.",
                "missing_requirements": ["bpic_diagnostics_dir"],
            }

        assert self.storage_state_path is not None
        assert self.diagnostics_dir is not None
        assert self.base_url is not None

        if not self.storage_state_path.exists():
            return {
                "status": "missing_storage_state",
                "summary": "BPIC motorcycle draft automation requires an existing storage_state file.",
                "missing_requirements": ["bpic_storage_state_path"],
            }

        resolved_inputs = _resolve_motorcycle_draft_inputs(Path(data_dir))
        resolved_data_dir = Path(str(resolved_inputs["data_dir"]))
        vehicle_path = resolved_inputs.get("vehicle_path")
        id_card_front_path = resolved_inputs.get("id_card_front_path")
        vehicle_doc_type = str(resolved_inputs.get("vehicle_doc_type") or "").strip() or None
        vehicle_profile = (
            dict(resolved_inputs.get("vehicle_profile"))
            if isinstance(resolved_inputs.get("vehicle_profile"), dict)
            else {}
        )
        vehicle_profile_path = str(resolved_inputs.get("vehicle_profile_path") or "").strip() or None
        missing_files = list(resolved_inputs.get("missing_files") or [])
        if missing_files:
            return {
                "status": "missing_files",
                "summary": "BPIC motorcycle draft automation requires 身份证人像 and one vehicle document.",
                "missing_files": missing_files,
            }

        target_url = _proposalnew_url(self.base_url)
        flow_dir_name = "motorcycle_payment_qr" if submit_underwriting else "motorcycle_draft"
        output_dir = (self.diagnostics_dir / flow_dir_name / _timestamp_label()).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        dialogs: list[dict[str, Any]] = []
        steps: list[dict[str, Any]] = []
        stages: list[dict[str, Any]] = []
        wait_for_manual_close = False
        premium_calculation: dict[str, Any] = {}
        underwriting_submission: dict[str, Any] | None = None
        payment_qr_result: dict[str, Any] | None = None
        normalized_vehicle_profile: dict[str, Any] = {}
        vehicle_identity_baseline: dict[str, Any] = {}
        resolved_mobile: str | None = None
        resolved_policy_email: str | None = None
        resolved_postal_code = str(postal_code or "").strip() or BPIC_MOTORCYCLE_TEST_DEFAULTS["postal_code"]
        automation_exception: dict[str, Any] | None = None
        accident_catalog = self._load_accident_product_catalog()
        accident_resolution: dict[str, Any] | None = None
        if include_accident:
            accident_resolution = _resolve_bpic_accident_package(
                accident_catalog,
                requested_amount=accident_amount,
            )
            if not accident_resolution.get("ok"):
                result_path = output_dir / "draft-result.json"
                payload = {
                    "status": "accident_package_unavailable",
                    "summary": "BPIC 意外险方案未配置完成，当前无法自动选择对应产品。",
                    "generated_at": datetime.now(HK_TZ).isoformat(),
                    "carrier_code": self.carrier_code,
                    "target_url": target_url,
                    "data_dir": str(resolved_data_dir),
                    "resolved_inputs": {
                        "include_accident": include_accident,
                        "accident_amount": accident_resolution.get("resolved_amount"),
                    },
                    "accident_catalog": {
                        "source_path": accident_catalog.get("source_path"),
                        "default_amount": accident_catalog.get("default_amount"),
                        "available_amounts": accident_resolution.get("available_amounts"),
                    },
                    "accident_resolution": accident_resolution,
                    "output_dir": str(output_dir),
                    "result_path": str(result_path),
                }
                result_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                return payload

        try:
            with sync_playwright() as playwright:
                browser = playwright.firefox.launch(headless=headless)
                try:
                    context = browser.new_context(
                        storage_state=str(self.storage_state_path),
                        viewport={"width": 1600, "height": 2200},
                    )
                    page = context.new_page()
                    page.on(
                        "dialog",
                        lambda dialog: (
                            dialogs.append({"type": dialog.type, "message": dialog.message}),
                            dialog.dismiss(),
                        ),
                    )
                    page.goto(target_url, wait_until="domcontentloaded", timeout=120000)
                    page.wait_for_timeout(8000)

                    steps.append(
                        {
                            "action": "set_checkbox",
                            "selector": "input[ng-model='infoToView.CIFlag']",
                            "checked": True,
                            "applied": _set_checkbox_state(page, "input[ng-model='infoToView.CIFlag']", checked=True),
                        }
                    )

                    steps.extend(self._apply_field_catalog_scenario(page, "motorcycle_personal_agent"))
                    steps.append(
                        {
                            "action": "field_catalog_notice",
                            "description": "proposalnew field catalog was reconstructed and is treated as a hint only; selector decisions must be verified from live HTML diagnostics.",
                            "applied": False,
                            "field_catalog_path": str(
                                (
                                    self.diagnostics_dir
                                    / "field_catalog"
                                    / "proposalnew-field-catalog-20260327-212708.json"
                                ).resolve()
                            ),
                        }
                    )

                    stages.append(self._capture_motorcycle_draft_stage(page, output_dir=output_dir, stage_name="before_upload"))

                    assert id_card_front_path is not None
                    page.locator("#OCRPolicyHolder").set_input_files(str(id_card_front_path))
                    page.wait_for_timeout(8000)
                    stages.append(self._capture_motorcycle_draft_stage(page, output_dir=output_dir, stage_name="after_id_card_upload"))

                    if vehicle_doc_type == "vehicle_license":
                        assert vehicle_path is not None
                        page.locator("#OCRVehicle").set_input_files(str(vehicle_path))
                        page.wait_for_timeout(8000)
                        vehicle_upload_stage = self._capture_motorcycle_draft_stage(
                            page,
                            output_dir=output_dir,
                            stage_name="after_vehicle_upload",
                        )
                        stages.append(vehicle_upload_stage)
                        vehicle_upload_fields = (
                            vehicle_upload_stage.get("key_fields")
                            if isinstance(vehicle_upload_stage, dict)
                            else {}
                        )
                        if not isinstance(vehicle_upload_fields, dict):
                            vehicle_upload_fields = {}
                        if _motorcycle_vehicle_fields_need_jingyou_fill(vehicle_upload_fields):
                            jingyou_vehicle_model = str(
                                vehicle_upload_fields.get("vehicle_model")
                                or (vehicle_profile or {}).get("vehicle_model")
                                or ""
                            ).strip()
                            if jingyou_vehicle_model:
                                jingyou_result = _apply_bpic_jingyou_vehicle_model(
                                    page,
                                    vehicle_model=jingyou_vehicle_model,
                                    output_dir=output_dir,
                                    stage_name="after_vehicle_upload",
                                )
                                steps.append(
                                    {
                                        "action": "jingyou_vehicle_model",
                                        "vehicle_model": jingyou_vehicle_model,
                                        "result": jingyou_result,
                                        "reason": "fill_missing_vehicle_runtime_fields",
                                    }
                                )
                                if jingyou_result.get("ok"):
                                    stages.append(
                                        self._capture_motorcycle_draft_stage(
                                            page,
                                            output_dir=output_dir,
                                            stage_name="after_vehicle_jingyou_fill",
                                        )
                                    )
                    else:
                        manual_vehicle_profile = _normalize_motorcycle_vehicle_profile(
                            vehicle_doc_type="vehicle_certificate",
                            vehicle_profile=vehicle_profile,
                            key_fields=None,
                        )
                        required_manual_fields = [
                            field_name
                            for field_name in ("vehicle_model", "vin", "engine_number")
                            if not str(manual_vehicle_profile.get(field_name) or "").strip()
                        ]
                        if required_manual_fields:
                            return {
                                "status": "missing_runtime_values",
                                "summary": "BPIC motorcycle draft automation needs vehicle_profile sidecar data for vehicle-certificate flows.",
                                "missing_runtime_fields": required_manual_fields,
                                "vehicle_doc_type": vehicle_doc_type,
                                "vehicle_profile_path": vehicle_profile_path,
                                "result_path": str(output_dir / "draft-result.json"),
                                "output_dir": str(output_dir),
                                "stages": stages,
                                "dialogs": dialogs,
                            }

                        new_car_result = _set_checkbox_state(
                            page,
                            "input[ng-model='proposal.insuredObject.policyCar.isNewCar']",
                            checked=True,
                            wait_ms=1200,
                        )
                        steps.append(
                            {
                                "action": "set_checkbox",
                                "selector": "input[ng-model='proposal.insuredObject.policyCar.isNewCar']",
                                "checked": True,
                                "description": "新车场景勾选未上牌",
                                "applied": new_car_result,
                            }
                        )
                        if not new_car_result:
                            return {
                                "status": "automation_failed",
                                "summary": "BPIC motorcycle draft automation could not mark the vehicle as 未上牌.",
                                "vehicle_doc_type": vehicle_doc_type,
                                "result_path": str(output_dir / "draft-result.json"),
                                "output_dir": str(output_dir),
                                "steps": steps,
                                "stages": stages,
                                "dialogs": dialogs,
                            }

                        manual_input_operations = (
                            ("input[ng-model='proposal.insuredObject.policyCar.VIN']", str(manual_vehicle_profile["vin"]), "车架号"),
                            ("input[ng-model='proposal.insuredObject.policyCar.engine']", str(manual_vehicle_profile["engine_number"]), "发动机号"),
                        )
                        for selector, value, description in manual_input_operations:
                            applied = _set_input_value(page, selector, value)
                            steps.append(
                                {
                                    "action": "set_input",
                                    "selector": selector,
                                    "value": value,
                                    "description": description,
                                    "applied": applied,
                                }
                            )
                            if not applied:
                                return {
                                    "status": "automation_failed",
                                    "summary": f"BPIC motorcycle draft automation failed while filling {description}.",
                                    "vehicle_doc_type": vehicle_doc_type,
                                    "result_path": str(output_dir / "draft-result.json"),
                                    "output_dir": str(output_dir),
                                    "steps": steps,
                                    "stages": stages,
                                    "dialogs": dialogs,
                                }

                        jingyou_result = _apply_bpic_jingyou_vehicle_model(
                            page,
                            vehicle_model=str(manual_vehicle_profile["vehicle_model"]),
                            output_dir=output_dir,
                            stage_name="after_id_card_upload",
                        )
                        steps.append(
                            {
                                "action": "jingyou_vehicle_model",
                                "vehicle_model": str(manual_vehicle_profile["vehicle_model"]),
                                "result": jingyou_result,
                            }
                        )
                        if not jingyou_result.get("ok"):
                            return {
                                "status": "automation_failed",
                                "summary": "BPIC motorcycle draft automation could not apply the 精友车型 lookup flow.",
                                "vehicle_doc_type": vehicle_doc_type,
                                "vehicle_profile_path": vehicle_profile_path,
                                "result_path": str(output_dir / "draft-result.json"),
                                "output_dir": str(output_dir),
                                "steps": steps,
                                "stages": stages,
                                "dialogs": dialogs,
                            }

                        stages.append(
                            self._capture_motorcycle_draft_stage(
                                page,
                                output_dir=output_dir,
                                stage_name="after_vehicle_manual_fill",
                            )
                        )

                    last_stage = stages[-1]
                    key_fields = last_stage.get("key_fields", {}) if isinstance(last_stage, dict) else {}
                    if not isinstance(key_fields, dict):
                        key_fields = {}

                    normalized_vehicle_profile = _normalize_motorcycle_vehicle_profile(
                        vehicle_doc_type=vehicle_doc_type or "vehicle_license",
                        vehicle_profile=vehicle_profile,
                        key_fields=key_fields,
                    )
                    motorcycle_class = str(normalized_vehicle_profile.get("vehicle_class") or "").strip()
                    resolved_plate_color_label = str(normalized_vehicle_profile.get("plate_color_label") or "").strip()
                    resolved_plate_type_label = str(normalized_vehicle_profile.get("plate_type_label") or "").strip()
                    resolved_license_category_label = str(
                        normalized_vehicle_profile.get("license_category_label") or ""
                    ).strip()
                    steps.append(
                        {
                            "action": "resolve_motorcycle_classification",
                            "result": {
                                "vehicle_class": motorcycle_class,
                                "vehicle_class_display": normalized_vehicle_profile.get("vehicle_class_display"),
                                "license_category_code": normalized_vehicle_profile.get("license_category_code"),
                                "license_category_label": resolved_license_category_label,
                                "plate_color_label": resolved_plate_color_label,
                                "plate_type_label": resolved_plate_type_label,
                                "source": normalized_vehicle_profile.get("vehicle_class_source"),
                            },
                        }
                    )
                    if not all((motorcycle_class, resolved_plate_color_label, resolved_plate_type_label, resolved_license_category_label)):
                        return {
                            "status": "missing_runtime_values",
                            "summary": "BPIC motorcycle draft automation could not determine whether the motorcycle is 轻便 or 普通 from the current materials.",
                            "result_path": str(output_dir / "draft-result.json"),
                            "output_dir": str(output_dir),
                            "vehicle_profile": normalized_vehicle_profile,
                            "stages": stages,
                            "dialogs": dialogs,
                        }

                    resolved_mobile = str(mobile or key_fields.get("policy_holder_phone") or "").strip() or None
                    resolved_policy_email = str(policy_email or key_fields.get("policy_holder_email") or key_fields.get("insured_email") or "").strip() or None
                    if resolved_mobile is None:
                        return {
                            "status": "missing_runtime_values",
                            "summary": "BPIC motorcycle draft automation still needs a mobile number after OCR prefill.",
                            "result_path": str(output_dir / "draft-result.json"),
                            "output_dir": str(output_dir),
                            "stages": stages,
                            "dialogs": dialogs,
                        }
                    if resolved_policy_email is None:
                        return {
                            "status": "missing_runtime_values",
                            "summary": "BPIC motorcycle draft automation still needs a policy email before it can proceed.",
                            "result_path": str(output_dir / "draft-result.json"),
                            "output_dir": str(output_dir),
                            "stages": stages,
                            "dialogs": dialogs,
                        }

                    resolved_postal_code = str(postal_code or key_fields.get("policy_holder_postal_code") or "").strip() or BPIC_MOTORCYCLE_TEST_DEFAULTS["postal_code"]
                    resolved_energy_label = _resolve_motorcycle_energy_label(
                        fuel_type=str(normalized_vehicle_profile.get("fuel_type") or ""),
                        vehicle_model=str(normalized_vehicle_profile.get("vehicle_model") or key_fields.get("vehicle_model") or ""),
                    )
                    register_date = str(normalized_vehicle_profile.get("register_date") or "").strip() or None
                    transfer_date = str(normalized_vehicle_profile.get("transfer_date") or "").strip() or register_date

                    steps.append(
                        {
                            "action": "set_checkbox",
                            "selector": "input[ng-model='infoToView.BIFlag']",
                            "checked": False,
                            "description": "上传证件后取消商业险勾选",
                            "applied": _set_checkbox_state(page, "input[ng-model='infoToView.BIFlag']", checked=False),
                        }
                    )

                    department_result = _apply_bpic_button_lookup_selection(
                        page,
                        value=department_name,
                        kind="department",
                    )
                    if not department_result.get("ok"):
                        department_result = _apply_angular_typeahead_selection(
                            page,
                            selector="#comName",
                            value=department_name,
                            kind="department",
                        )
                    if not department_result.get("selected"):
                        department_result = _select_typeahead_value(
                            page,
                            input_selector="#comName",
                            value=department_name,
                        )
                    steps.append(
                        {
                            "action": "department_lookup",
                            "field": "department_name",
                            "value": department_name,
                            "result": department_result,
                        }
                    )

                    policy_city = BPIC_MOTORCYCLE_TEST_DEFAULTS["policy_city"]
                    policy_county = BPIC_MOTORCYCLE_TEST_DEFAULTS["policy_county"]
                    city_selected = _select_option_by_label(
                        page,
                        "#cityCode",
                        policy_city,
                        wait_ms=1500,
                    )
                    steps.append(
                        {
                            "action": "select_option",
                            "field": "policy_city",
                            "selector": "#cityCode",
                            "label": policy_city,
                            "applied": city_selected,
                        }
                    )
                    county_selected = _select_option_by_label(
                        page,
                        "#countyCode",
                        policy_county,
                        wait_ms=1500,
                    )
                    if not county_selected:
                        fallback_county = _select_first_nonempty_option(page, "#countyCode", wait_ms=1500)
                        county_selected = fallback_county is not None
                        steps.append(
                            {
                                "action": "select_first_option",
                                "field": "policy_county",
                                "selector": "#countyCode",
                                "selected": fallback_county,
                                "applied": county_selected,
                            }
                        )
                    else:
                        steps.append(
                            {
                                "action": "select_option",
                                "field": "policy_county",
                                "selector": "#countyCode",
                                "label": policy_county,
                                "applied": county_selected,
                            }
                        )

                    agent_result = _apply_bpic_button_lookup_selection(
                        page,
                        value=agent_name,
                        kind="agent",
                    )
                    if not agent_result.get("ok"):
                        agent_result = _apply_angular_typeahead_selection(
                            page,
                            selector="input[ng-model='infoToView.agentName']",
                            value=agent_name,
                            kind="agent",
                        )
                    if not agent_result.get("selected"):
                        agent_result = _select_typeahead_value(
                            page,
                            input_selector="input[ng-model='infoToView.agentName']",
                            value=agent_name,
                        )
                    steps.append(
                        {
                            "action": "agent_lookup",
                            "field": "agent_name",
                            "value": agent_name,
                            "result": agent_result,
                        }
                    )

                    agreement_value = _select_first_nonempty_option(page, "select[ng-model='proposal.saleInfo.agreementNo']")
                    steps.append(
                        {
                            "action": "select_first_option",
                            "field": "agreement_no",
                            "selected": agreement_value,
                            "applied": agreement_value is not None,
                        }
                    )

                    handler_result = _apply_bpic_handler_selection(page, value=handler_name)
                    if not handler_result.get("ok"):
                        handler_result = _apply_angular_typeahead_selection(
                            page,
                            selector="#handlerName",
                            value=handler_name,
                            kind="handler",
                        )
                    if not handler_result.get("selected"):
                        handler_result = _select_typeahead_value(
                            page,
                            input_selector="#handlerName",
                            value=handler_name,
                            remove_readonly=True,
                        )
                    steps.append(
                        {
                            "action": "handler_lookup",
                            "field": "handler_name",
                            "value": handler_name,
                            "result": handler_result,
                        }
                    )

                    identify_result = _apply_bpic_identify_zx_selection(page)
                    steps.append(
                        {
                            "action": "identify_zx_selection",
                            "field": "identify_type",
                            "result": identify_result,
                        }
                    )

                    select_operations = (
                        ("select[ng-model='proposal.insuredObject.policyCar.plateColorCode']", resolved_plate_color_label, "号牌底色"),
                        ("select[ng-model='proposal.insuredObject.policyCar.chgTypeFlag']", "非过户", "过户类别标识"),
                        ("select[ng-model='proposal.insuredObject.policyCar.plateType']", resolved_plate_type_label, "号牌种类代码"),
                        ("select[ng-model='proposal.insuredObject.simpleStadarCar.energyTypes']", resolved_energy_label, "能源（燃料）种类"),
                        ("select[ng-model='proposal.insuredObject.policyCar.licenseCategory']", resolved_license_category_label, "车辆类型描述"),
                        ("select[ng-model='proposal.insuredObject.policyCar.countryNature']", "B-国产", "A/B类"),
                        ("select[ng-model='proposal.insuredObject.policyCar.colorCode']", "其他", "车身颜色"),
                        ("select[ng-model='proposal.customer.policyHolder.appliInsuredRelation']", "01-本人", "投保人与被保险人关系"),
                        ("select[ng-model='proposal.customer.policyHolder.appliCitizenshipBC']", "境内", "投保人国籍"),
                        ("select[ng-model='proposal.customer.policyHolder.appliCountryBC']", "中国大陆", "投保人所属国家"),
                    )
                    for selector, label, description in select_operations:
                        applied = _select_option_by_label(page, selector, label)
                        steps.append(
                            {
                                "action": "select_option",
                                "selector": selector,
                                "label": label,
                                "description": description,
                                "applied": applied,
                            }
                        )

                    if register_date is not None:
                        applied = _set_input_value(page, "#registerDate", register_date)
                        steps.append(
                            {
                                "action": "set_input",
                                "selector": "#registerDate",
                                "value": register_date,
                                "description": "初次登记日期",
                                "applied": applied,
                            }
                        )
                    if transfer_date is not None:
                        applied = _set_input_value(page, "#transferDate", transfer_date)
                        steps.append(
                            {
                                "action": "set_input",
                                "selector": "#transferDate",
                                "value": transfer_date,
                                "description": "转移登记日期(最新发证日期)",
                                "applied": applied,
                            }
                        )

                    input_operations = (
                        ("input[ng-model='proposal.customer.policyHolder.mobile']", resolved_mobile, "投保人移动电话"),
                        ("input[ng-model='proposal.customer.policyHolder.postCode']", resolved_postal_code, "投保人邮政编码"),
                        ("input[ng-model='proposal.customer.policyHolder.email']", resolved_policy_email, "投保人电子邮箱"),
                        (
                            "input[ng-model='proposal.insuredObject.policyCar.maxDesignSpeed']",
                            str(normalized_vehicle_profile.get("max_design_speed") or "25"),
                            "最高设计车速",
                        ),
                        ("input[ng-model='CI.tax.taxPayerName']", str(key_fields.get("insured_name") or key_fields.get("policy_holder_name") or ""), "纳税人名称"),
                    )
                    for selector, value, description in input_operations:
                        if not str(value).strip():
                            steps.append(
                                {
                                    "action": "set_input",
                                    "selector": selector,
                                    "description": description,
                                    "applied": False,
                                    "reason": "empty_value",
                                }
                            )
                            continue
                        applied = _set_input_value(page, selector, str(value))
                        steps.append(
                            {
                                "action": "set_input",
                                "selector": selector,
                                "value": str(value),
                                "description": description,
                                "applied": applied,
                            }
                        )

                    steps.append(
                        {
                            "action": "click_radio",
                            "field": "verify_status",
                            "value": "1",
                            "description": "验证情况=已验证",
                            "applied": _click_radio_by_value(
                                page,
                                "input[ng-model='proposal.insuredObject.policyCar.verifyStatus']",
                                "1",
                            ),
                        }
                    )
                    steps.append(
                        {
                            "action": "click_radio",
                            "field": "car_check_status",
                            "value": "4",
                            "description": "验车情况=免验车",
                            "applied": _click_radio_by_value(
                                page,
                                "input[ng-model='proposal.insuredObject.policyCar.carCheckStatus']",
                                "4",
                            ),
                        }
                    )
                    steps.append(
                        {
                            "action": "click_radio",
                            "field": "car_check_reason",
                            "value": "2",
                            "description": "免验原因=单保责任险类业务",
                            "applied": _click_radio_by_value(
                                page,
                                "input[ng-model='proposal.insuredObject.policyCar.carCheckReason']",
                                "2",
                            ),
                        }
                    )

                    tax_sync_result = _sync_bpic_tax_models(page)
                    steps.append(
                        {
                            "action": "sync_tax_models",
                            "field": "ci_tax",
                            "result": tax_sync_result,
                        }
                    )

                    if include_accident:
                        assert accident_resolution is not None
                        accident_package = accident_resolution.get("package")
                        if isinstance(accident_package, dict):
                            steps.extend(
                                self._apply_motorcycle_accident_package(
                                    page,
                                    package=accident_package,
                                    policy_province=BPIC_MOTORCYCLE_TEST_DEFAULTS["policy_province"],
                                    policy_city=str(key_fields.get("policy_city") or BPIC_MOTORCYCLE_TEST_DEFAULTS["policy_city"]),
                                    policy_county=str(key_fields.get("policy_county") or BPIC_MOTORCYCLE_TEST_DEFAULTS["policy_county"]),
                                    dialogs=dialogs,
                                    output_dir=output_dir,
                                )
                            )

                    stages.append(self._capture_motorcycle_draft_stage(page, output_dir=output_dir, stage_name="draft_ready"))
                    vehicle_identity_baseline = _build_bpic_vehicle_identity_baseline(normalized_vehicle_profile)
                    premium_calculation = _attempt_bpic_premium_calculation(
                        page,
                        dialogs=dialogs,
                        dialog_start_index=len(dialogs),
                        vehicle_identity_baseline=vehicle_identity_baseline,
                    )
                    steps.append(
                        {
                            "action": "calculate_premium",
                            "result": premium_calculation,
                        }
                    )
                    stages.append(
                        self._capture_motorcycle_draft_stage(
                            page,
                            output_dir=output_dir,
                            stage_name="after_premium_calculation_attempt",
                        )
                    )
                    calculation_blocked = (
                        str(premium_calculation.get("reason") or "").strip() == "vehicle_identity_validation_failed"
                    )
                    if submit_underwriting and not calculation_blocked:
                        underwriting_submission = _attempt_bpic_underwriting_submission(
                            page,
                            dialogs=dialogs,
                            dialog_start_index=len(dialogs),
                        )
                        steps.append(
                            {
                                "action": "submit_underwriting",
                                "result": underwriting_submission,
                            }
                        )
                        stages.append(
                            self._capture_motorcycle_draft_stage(
                                page,
                                output_dir=output_dir,
                                stage_name="after_underwriting_submission_attempt",
                            )
                        )

                        submission_feedback = underwriting_submission.get("feedback") if isinstance(underwriting_submission, dict) else {}
                        submission_order_no = (
                            str(submission_feedback.get("order_no") or "").strip()
                            if isinstance(submission_feedback, dict)
                            else ""
                        )
                        submission_proposal_numbers = (
                            dict(submission_feedback.get("proposal_numbers"))
                            if isinstance(submission_feedback, dict)
                            and isinstance(submission_feedback.get("proposal_numbers"), dict)
                            else {}
                        )
                        primary_proposal_no = next(
                            (str(item).strip() for item in submission_proposal_numbers.values() if str(item).strip()),
                            None,
                        )
                        if fetch_payment_qr and submission_order_no:
                            payment_qr_result = _attempt_bpic_payment_qr_flow(
                                page,
                                base_url=self.base_url,
                                order_no=submission_order_no,
                                proposal_no=primary_proposal_no,
                                output_dir=output_dir,
                                dialogs=dialogs,
                            )
                            steps.append(
                                {
                                    "action": "capture_payment_qr",
                                    "result": payment_qr_result,
                                }
                            )
                        wait_for_manual_close = not headless
                    elif submit_underwriting and calculation_blocked:
                        steps.append(
                            {
                                "action": "submit_underwriting",
                                "skipped": True,
                                "reason": "vehicle_identity_validation_failed",
                            }
                        )
                    if wait_for_manual_close:
                        _wait_for_visible_draft_confirmation()
                    context.close()
                finally:
                    browser.close()
        except Exception as exc:
            automation_exception = {
                "type": type(exc).__name__,
                "message": str(exc),
                "traceback": traceback.format_exc(),
            }

        result_filename = "payment-qr-result.json" if submit_underwriting else "draft-result.json"
        result_path = output_dir / result_filename
        if automation_exception is not None:
            status = "automation_failed"
            summary = "BPIC motorcycle automation failed before the final result payload could be completed."
        elif submit_underwriting:
            submit_feedback = underwriting_submission.get("feedback") if isinstance(underwriting_submission, dict) else {}
            submit_order_no = (
                str(submit_feedback.get("order_no") or "").strip()
                if isinstance(submit_feedback, dict)
                else ""
            )
            submit_proposal_numbers = (
                dict(submit_feedback.get("proposal_numbers"))
                if isinstance(submit_feedback, dict) and isinstance(submit_feedback.get("proposal_numbers"), dict)
                else {}
            )
            if isinstance(payment_qr_result, dict) and payment_qr_result.get("ok"):
                status = "completed"
                summary = "BPIC motorcycle underwriting submission completed and payment QR was saved."
            elif submit_order_no or submit_proposal_numbers:
                status = "submitted_without_payment_qr" if fetch_payment_qr else "submitted"
                summary = (
                    "BPIC motorcycle underwriting submission completed, but payment QR capture did not finish."
                    if fetch_payment_qr
                    else "BPIC motorcycle underwriting submission completed."
                )
            else:
                status = "submission_incomplete"
                summary = "BPIC motorcycle underwriting submission did not reach a confirmed final state."
        else:
            status = "completed"
            summary = "BPIC motorcycle draft automation completed, attempted premium calculation, and stopped before submission."
        payload = {
            "status": status,
            "summary": summary,
            "generated_at": datetime.now(HK_TZ).isoformat(),
            "carrier_code": self.carrier_code,
            "target_url": target_url,
            "data_dir": str(resolved_data_dir),
            "vehicle_path": str(vehicle_path) if vehicle_path is not None else None,
            "id_card_front_path": str(id_card_front_path) if id_card_front_path is not None else None,
            "vehicle_doc_type": vehicle_doc_type,
            "vehicle_profile_path": vehicle_profile_path,
            "resolved_inputs": {
                "department_name": department_name,
                "agent_name": agent_name,
                "handler_name": handler_name,
                "policy_email": resolved_policy_email,
                "postal_code": resolved_postal_code,
                "mobile": resolved_mobile,
                "vehicle_profile": normalized_vehicle_profile,
                "include_accident": include_accident,
                "accident_amount": accident_resolution.get("resolved_amount") if isinstance(accident_resolution, dict) else None,
                "accident_package": accident_resolution.get("package") if isinstance(accident_resolution, dict) else None,
                "submit_underwriting": submit_underwriting,
                "fetch_payment_qr": fetch_payment_qr,
            },
            "accident_catalog": {
                "source_path": accident_catalog.get("source_path"),
                "default_amount": accident_catalog.get("default_amount"),
            },
            "accident_resolution": accident_resolution,
            "premium_calculation": premium_calculation,
            "underwriting_submission": underwriting_submission,
            "payment_qr": payment_qr_result,
            "automation_exception": automation_exception,
            "steps": steps,
            "dialogs": dialogs,
            "stages": stages,
            "output_dir": str(output_dir),
            "result_path": str(result_path),
        }
        result_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return payload

    def run_motorcycle_payment_qr(
        self,
        *,
        data_dir: Path,
        headless: bool = True,
        department_name: str = BPIC_MOTORCYCLE_TEST_DEFAULTS["department_name"],
        agent_name: str = BPIC_MOTORCYCLE_TEST_DEFAULTS["agent_name"],
        handler_name: str = BPIC_MOTORCYCLE_TEST_DEFAULTS["handler_name"],
        policy_email: str | None = None,
        postal_code: str = BPIC_MOTORCYCLE_TEST_DEFAULTS["postal_code"],
        mobile: str | None = None,
        include_accident: bool = False,
        accident_amount: int | None = None,
    ) -> dict[str, Any]:
        return self.run_motorcycle_draft(
            data_dir=data_dir,
            headless=headless,
            department_name=department_name,
            agent_name=agent_name,
            handler_name=handler_name,
            policy_email=policy_email,
            postal_code=postal_code,
            mobile=mobile,
            include_accident=include_accident,
            accident_amount=accident_amount,
            submit_underwriting=True,
            fetch_payment_qr=True,
        )

    def _capture_motorcycle_draft_stage(
        self,
        page: Page,
        *,
        output_dir: Path,
        stage_name: str,
    ) -> dict[str, Any]:
        snapshot = self._capture_motorcycle_prefill_stage(page, output_dir=output_dir, stage_name=stage_name)
        key_fields = snapshot.setdefault("key_fields", {})
        sale_info_snapshot = _capture_bpic_sale_info(page)
        if isinstance(key_fields, dict):
            key_fields.update(
                {
                    "department_name": _locator_input_value(page, "#comName"),
                    "agent_name": _locator_input_value(page, "input[ng-model='infoToView.agentName']"),
                    "agreement_no": _locator_selected_text(page, "select[ng-model='proposal.saleInfo.agreementNo']"),
                    "handler_name": _locator_input_value(page, "#handlerName"),
                    "handler_phone": _locator_input_value(page, "input[ng-model='proposal.saleInfo.handlerPhone']"),
                    "policy_city": _locator_selected_text(page, "#cityCode"),
                    "policy_county": _locator_selected_text(page, "#countyCode"),
                    "identify_type": _locator_selected_text(page, "select[ng-model='proposal.saleInfo.identifyType']"),
                    "identify_detail": _locator_selected_text(page, "select[ng-model='proposal.saleInfo.identifyDetail']"),
                    "identify_info": _locator_selected_text(page, "select[ng-model='proposal.saleInfo.identifyInfo']"),
                    "business_attribute": _locator_selected_text(page, "select[ng-model='proposal.saleInfo.businessAttribute']"),
                    "policy_holder_email": _locator_input_value(page, "input[ng-model='proposal.customer.policyHolder.email']"),
                    "policy_holder_address_province": _locator_input_value(page, "input[ng-model='proposal.customer.policyHolder.address1Name']"),
                    "policy_holder_address_city": _locator_input_value(page, "input[ng-model='proposal.customer.policyHolder.address2Name']"),
                    "policy_holder_address_county": _locator_input_value(page, "input[ng-model='proposal.customer.policyHolder.address3Name']"),
                    "policy_holder_address_detail": _locator_input_value(page, "input[ng-model='proposal.customer.policyHolder.insuredAddress']"),
                    "policy_holder_relation": _locator_selected_text(page, "select[ng-model='proposal.customer.policyHolder.appliInsuredRelation']"),
                    "policy_holder_citizenship": _locator_selected_text(page, "select[ng-model='proposal.customer.policyHolder.appliCitizenshipBC']"),
                    "policy_holder_country": _locator_selected_text(page, "select[ng-model='proposal.customer.policyHolder.appliCountryBC']"),
                    "register_date": _locator_input_value(page, "#registerDate"),
                    "transfer_date": _locator_input_value(page, "#transferDate"),
                    "plate_type": _locator_selected_text(page, "select[ng-model='proposal.insuredObject.policyCar.plateType']"),
                    "energy_type": _locator_selected_text(page, "select[ng-model='proposal.insuredObject.simpleStadarCar.energyTypes']"),
                    "license_category": _locator_selected_text(page, "select[ng-model='proposal.insuredObject.policyCar.licenseCategory']"),
                    "max_design_speed": _locator_input_value(page, "input[ng-model='proposal.insuredObject.policyCar.maxDesignSpeed']"),
                    "approved_passengers_capacity": _locator_input_value(
                        page,
                        "input[ng-model='proposal.insuredObject.simpleStadarCar.approvedPassengersCapacity']",
                    ),
                    "approved_load": _locator_input_value(
                        page,
                        "input[ng-model='proposal.insuredObject.simpleStadarCar.approvedLoad']",
                    ),
                    "displacement": _locator_input_value(
                        page,
                        "input[ng-model='proposal.insuredObject.simpleStadarCar.displacement']",
                    ),
                    "power": _locator_input_value(
                        page,
                        "input[ng-model='proposal.insuredObject.simpleStadarCar.power']",
                    ),
                    "country_nature": _locator_selected_text(page, "select[ng-model='proposal.insuredObject.policyCar.countryNature']"),
                    "vehicle_color": _locator_selected_text(page, "select[ng-model='proposal.insuredObject.policyCar.colorCode']"),
                    "tax_payer_name": _locator_input_value(page, "input[ng-model='CI.tax.taxPayerName']"),
                    "tax_payer_identification_code": _locator_input_value(page, "input[ng-model='CI.tax.taxPayerIdentificationCode']"),
                    "tax_payer_identify_number": _locator_input_value(page, "input[ng-model='CI.tax.taxPayerIdentifyNumber']"),
                    "tax_unladen_mass": _locator_input_value(page, "input[ng-model='CI.tax.unladenMass']"),
                    "vehicle_unladen_mass": _locator_input_value(page, "input[ng-model='proposal.insuredObject.simpleStadarCar.unladenMass']"),
                    "accident_enabled": _locator_checked(page, "input[ng-model='products.insureTA']"),
                    "accident_tb_mode": _current_selected_option_by_selector(page, "select[ng-model='proposal.tbMode']"),
                    "accident_row_count": page.locator("select[ng-model='product.classCode']").count(),
                    "accident_risk_type": _current_selected_option_by_selector(page, "select[ng-model='product.classCode']"),
                    "accident_risk_name": _current_selected_option_by_selector(page, "select[ng-model='product.riskCode']"),
                    "accident_product_name": _current_selected_option_by_selector(page, "select[ng-model='product.productKey']"),
                    "accident_plan_name": _current_selected_option_by_selector(page, "select[ng-model='product.comboCode']"),
                    "accident_quantity": _current_selected_option_by_selector(page, "select[ng-model='product.perunit']"),
                    "submit_modal_state": _capture_bpic_submit_modal_state(page),
                }
            )
            key_fields.update(sale_info_snapshot)
        snapshot["calculation_state"] = _capture_bpic_calculation_state(page)
        return snapshot

    def prepare_case(self, case: IssuanceCase) -> PreparationResult:
        missing_case_fields = _missing_bpic_motorcycle_materials(list(case.received_materials_json))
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
