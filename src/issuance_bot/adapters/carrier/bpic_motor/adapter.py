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
    "department_name": "43100008--湖南郴州中心支公司常规业务一部",
    "agent_name": "M430203000391--陈永辉",
    "handler_name": "143049749--陈一男",
    "postal_code": "423000",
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
    options = _option_texts(page, f"{selector} option")
    if label not in options:
        return False
    locator.select_option(label=label)
    page.wait_for_timeout(wait_ms)
    return True


def _select_first_nonempty_option(page: Page, selector: str, *, wait_ms: int = 1800) -> str | None:
    locator = page.locator(selector)
    if locator.count() <= 0:
        return None
    try:
        options = locator.first.locator("option")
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
        locator.select_option(index=index)
        page.wait_for_timeout(wait_ms)
        return text
    return None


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
    if checked:
        locator.first.check(force=True)
    else:
        locator.first.uncheck(force=True)
    page.wait_for_timeout(wait_ms)
    return True


def _set_input_value(page: Page, selector: str, value: str, *, wait_ms: int = 700) -> bool:
    locator = page.locator(selector)
    if locator.count() <= 0:
        return False
    locator.first.click()
    locator.first.fill(value)
    try:
        locator.first.blur()
    except PlaywrightError:
        page.keyboard.press("Tab")
    page.wait_for_timeout(wait_ms)
    return True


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
      }

      if (kind === 'handler') {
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


def _infer_motorcycle_energy_label(vehicle_model: str | None) -> str:
    model = (vehicle_model or "").strip()
    if "电" in model:
        return "1-纯电动"
    return "0-燃油"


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
                "plate_color": _locator_selected_text(page, "select[ng-model='proposal.insuredObject.policyCar.plateColorCode']"),
                "vin": _locator_input_value(page, "input[ng-model='proposal.insuredObject.policyCar.VIN']"),
                "engine_no": _locator_input_value(page, "input[ng-model='proposal.insuredObject.policyCar.engine']"),
                "vehicle_model": _locator_input_value(page, "#brandName"),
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

        resolved_data_dir = Path(data_dir).resolve()
        vehicle_path = resolved_data_dir / "行驶证.jpg"
        id_card_front_path = resolved_data_dir / "身份证人像.jpg"
        missing_files = [str(path) for path in (vehicle_path, id_card_front_path) if not path.exists()]
        if missing_files:
            return {
                "status": "missing_files",
                "summary": "BPIC motorcycle draft automation requires 行驶证.jpg and 身份证人像.jpg.",
                "missing_files": missing_files,
            }

        target_url = _proposalnew_url(self.base_url)
        output_dir = (self.diagnostics_dir / "motorcycle_draft" / _timestamp_label()).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        dialogs: list[dict[str, Any]] = []
        steps: list[dict[str, Any]] = []
        stages: list[dict[str, Any]] = []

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

                    steps.append(
                        {
                            "action": "set_checkbox",
                            "selector": "input[ng-model='infoToView.CIFlag']",
                            "checked": True,
                            "applied": _set_checkbox_state(page, "input[ng-model='infoToView.CIFlag']", checked=True),
                        }
                    )

                    steps.extend(self._apply_field_catalog_scenario(page, "motorcycle_personal_agent"))

                    stages.append(self._capture_motorcycle_draft_stage(page, output_dir=output_dir, stage_name="before_upload"))

                    page.locator("#OCRPolicyHolder").set_input_files(str(id_card_front_path))
                    page.wait_for_timeout(8000)
                    stages.append(self._capture_motorcycle_draft_stage(page, output_dir=output_dir, stage_name="after_id_card_upload"))

                    page.locator("#OCRVehicle").set_input_files(str(vehicle_path))
                    page.wait_for_timeout(8000)
                    stages.append(self._capture_motorcycle_draft_stage(page, output_dir=output_dir, stage_name="after_vehicle_upload"))

                    last_stage = stages[-1]
                    key_fields = last_stage.get("key_fields", {}) if isinstance(last_stage, dict) else {}
                    if not isinstance(key_fields, dict):
                        key_fields = {}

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
                    resolved_energy_label = _infer_motorcycle_energy_label(str(key_fields.get("vehicle_model") or ""))
                    register_date = str(key_fields.get("register_date") or "").strip() or None
                    transfer_date = str(key_fields.get("transfer_date") or "").strip() or register_date

                    steps.append(
                        {
                            "action": "set_checkbox",
                            "selector": "input[ng-model='infoToView.BIFlag']",
                            "checked": False,
                            "description": "上传证件后取消商业险勾选",
                            "applied": _set_checkbox_state(page, "input[ng-model='infoToView.BIFlag']", checked=False),
                        }
                    )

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
                            "action": "typeahead",
                            "field": "department_name",
                            "value": department_name,
                            "result": department_result,
                        }
                    )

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
                            "action": "typeahead",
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
                            "action": "typeahead",
                            "field": "handler_name",
                            "value": handler_name,
                            "result": handler_result,
                        }
                    )

                    select_operations = (
                        ("select[ng-model='proposal.insuredObject.policyCar.plateColorCode']", "其他", "号牌底色"),
                        ("select[ng-model='proposal.insuredObject.policyCar.chgTypeFlag']", "非过户", "过户类别标识"),
                        ("select[ng-model='proposal.insuredObject.policyCar.plateType']", "07-两、三轮摩托车号牌", "号牌种类代码"),
                        ("select[ng-model='proposal.insuredObject.simpleStadarCar.energyTypes']", resolved_energy_label, "能源（燃料）种类"),
                        ("select[ng-model='proposal.insuredObject.policyCar.licenseCategory']", "M21普通二轮摩托车", "车辆类型描述"),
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
                        ("input[ng-model='proposal.insuredObject.policyCar.maxDesignSpeed']", "25", "最高设计车速"),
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

                    if include_accident:
                        steps.append(
                            {
                                "action": "set_checkbox",
                                "selector": "input[ng-model='products.insureTA']",
                                "checked": True,
                                "description": "勾选是否投保非车产品",
                                "applied": _set_checkbox_state(page, "input[ng-model='products.insureTA']", checked=True),
                            }
                        )

                    stages.append(self._capture_motorcycle_draft_stage(page, output_dir=output_dir, stage_name="draft_ready"))
                finally:
                    context.close()
            finally:
                browser.close()

        result_path = output_dir / "draft-result.json"
        payload = {
            "status": "completed",
            "summary": "BPIC motorcycle draft automation completed and stopped before premium calculation or submission.",
            "generated_at": datetime.now(HK_TZ).isoformat(),
            "carrier_code": self.carrier_code,
            "target_url": target_url,
            "data_dir": str(resolved_data_dir),
            "vehicle_path": str(vehicle_path),
            "id_card_front_path": str(id_card_front_path),
            "resolved_inputs": {
                "department_name": department_name,
                "agent_name": agent_name,
                "handler_name": handler_name,
                "policy_email": resolved_policy_email,
                "postal_code": resolved_postal_code,
                "mobile": resolved_mobile,
                "include_accident": include_accident,
            },
            "steps": steps,
            "dialogs": dialogs,
            "stages": stages,
            "output_dir": str(output_dir),
            "result_path": str(result_path),
        }
        result_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return payload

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
                    "policy_holder_email": _locator_input_value(page, "input[ng-model='proposal.customer.policyHolder.email']"),
                    "policy_holder_relation": _locator_selected_text(page, "select[ng-model='proposal.customer.policyHolder.appliInsuredRelation']"),
                    "policy_holder_citizenship": _locator_selected_text(page, "select[ng-model='proposal.customer.policyHolder.appliCitizenshipBC']"),
                    "policy_holder_country": _locator_selected_text(page, "select[ng-model='proposal.customer.policyHolder.appliCountryBC']"),
                    "register_date": _locator_input_value(page, "#registerDate"),
                    "transfer_date": _locator_input_value(page, "#transferDate"),
                    "plate_type": _locator_selected_text(page, "select[ng-model='proposal.insuredObject.policyCar.plateType']"),
                    "energy_type": _locator_selected_text(page, "select[ng-model='proposal.insuredObject.simpleStadarCar.energyTypes']"),
                    "license_category": _locator_selected_text(page, "select[ng-model='proposal.insuredObject.policyCar.licenseCategory']"),
                    "max_design_speed": _locator_input_value(page, "input[ng-model='proposal.insuredObject.policyCar.maxDesignSpeed']"),
                    "country_nature": _locator_selected_text(page, "select[ng-model='proposal.insuredObject.policyCar.countryNature']"),
                    "vehicle_color": _locator_selected_text(page, "select[ng-model='proposal.insuredObject.policyCar.colorCode']"),
                    "tax_payer_name": _locator_input_value(page, "input[ng-model='CI.tax.taxPayerName']"),
                }
            )
            key_fields.update(sale_info_snapshot)
        return snapshot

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
