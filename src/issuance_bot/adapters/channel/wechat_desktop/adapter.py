from __future__ import annotations

import hashlib
import json
import re
import shutil
import struct
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from issuance_bot.domain.enums import MessageType
from issuance_bot.services.channel_listener import compute_new_messages


class WeChatDesktopAdapter:
    """个人微信桌面端 RPA adapter。"""

    adapter_name = "channel.wechat_desktop"

    SESSION_LIST_ID = "session_list"
    CHAT_MESSAGE_LIST_ID = "chat_message_list"
    CHAT_INPUT_FIELD_ID = "chat_input_field"
    CURRENT_CHAT_NAME_LABEL_ID = "current_chat_name_label"
    SESSION_ITEM_PREFIX = "session_item_"
    SAVE_AS_MENU_DOWN_STEPS = 3
    MESSAGE_READ_SCROLL_STEPS = 3
    MESSAGE_READ_MAX_SCROLLS = 12
    MESSAGE_READ_MAX_STALLED_ROUNDS = 3
    MESSAGE_RESTORE_MAX_ATTEMPTS = 6
    MESSAGE_RESTORE_MAX_STALLED_ROUNDS = 2

    DEFAULT_WINDOW_TITLE = "微信"

    def __init__(
        self,
        *,
        window_title: str | None = None,
        save_dir: str | Path | None = None,
        screenshot_dir: str | Path | None = None,
        dependency_loader: Callable[[str], Any] | None = None,
        window_enumerator: Callable[[], list[dict[str, Any]]] | None = None,
    ) -> None:
        self._window_title = window_title or self.DEFAULT_WINDOW_TITLE
        self._save_dir = Path(save_dir or "var/channel/downloads")
        self._screenshot_dir = Path(screenshot_dir or "var/channel/screenshots")
        self._dependency_loader = dependency_loader or self._default_dependency_loader
        self._window_enumerator = window_enumerator or self._default_window_enumerator
        self._downloaded_hashes: dict[str, set[str]] = {}

        self._save_dir.mkdir(parents=True, exist_ok=True)
        self._screenshot_dir.mkdir(parents=True, exist_ok=True)

    def _default_dependency_loader(self, module_name: str) -> Any:
        import importlib

        return importlib.import_module(module_name)

    def _dependency_available(self, module_name: str) -> bool:
        try:
            self._dependency_loader(module_name)
            return True
        except Exception:
            return False

    def dependency_summary(self) -> dict[str, bool]:
        return {
            "pywinauto": self._dependency_available("pywinauto"),
            "win32gui": self._dependency_available("win32gui"),
            "pyautogui": self._dependency_available("pyautogui"),
            "win32clipboard": self._dependency_available("win32clipboard"),
            "win32api": self._dependency_available("win32api"),
            "win32con": self._dependency_available("win32con"),
        }

    def _default_window_enumerator(self) -> list[dict[str, Any]]:
        import win32gui

        windows: list[dict[str, Any]] = []

        def callback(hwnd: int, _: Any) -> None:
            if not win32gui.IsWindowVisible(hwnd):
                return
            title = win32gui.GetWindowText(hwnd)
            if not title:
                return
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            windows.append(
                {
                    "hwnd": hwnd,
                    "title": title,
                    "left": left,
                    "top": top,
                    "right": right,
                    "bottom": bottom,
                }
            )

        win32gui.EnumWindows(callback, None)
        return windows

    def get_window_status_summary(self, *, live_probe: bool = True) -> dict[str, Any]:
        dependencies = self.dependency_summary()
        has_locator_runtime = dependencies["pywinauto"] or dependencies["win32gui"]

        if not live_probe:
            return {
                "target_window_title": self._window_title,
                "locator_runtime_available": has_locator_runtime,
                "window_found": False,
                "status": "probe_not_run",
                "details": "Live window probing was skipped.",
                "dependencies": dependencies,
            }

        if not has_locator_runtime:
            return {
                "target_window_title": self._window_title,
                "locator_runtime_available": False,
                "window_found": False,
                "status": "runtime_unavailable",
                "details": "No supported runtime is available for live window detection.",
                "dependencies": dependencies,
            }

        windows = self._window_enumerator()
        candidates = [item for item in windows if self._window_title in str(item.get("title", ""))]
        if not candidates:
            return {
                "target_window_title": self._window_title,
                "locator_runtime_available": has_locator_runtime,
                "window_found": False,
                "status": "window_not_found",
                "details": "No visible WeChat desktop window matched the configured title.",
                "dependencies": dependencies,
            }

        large_candidates = [
            item
            for item in candidates
            if (int(item["right"]) - int(item["left"])) >= 300
            and (int(item["bottom"]) - int(item["top"])) >= 300
        ]
        selected = max(
            large_candidates or candidates,
            key=lambda item: (int(item["right"]) - int(item["left"])) * (int(item["bottom"]) - int(item["top"])),
        )
        left = int(selected["left"])
        top = int(selected["top"])
        right = int(selected["right"])
        bottom = int(selected["bottom"])
        return {
            "target_window_title": self._window_title,
            "locator_runtime_available": has_locator_runtime,
            "window_found": True,
            "status": "window_detected",
            "details": "A visible WeChat desktop window was detected.",
            "dependencies": dependencies,
            "hwnd": int(selected["hwnd"]),
            "title": str(selected["title"]),
            "bounds": {
                "left": left,
                "top": top,
                "right": right,
                "bottom": bottom,
                "width": right - left,
                "height": bottom - top,
            },
        }

    def _get_wechat_window(self) -> dict[str, Any]:
        if not self._dependency_available("pywinauto"):
            raise RuntimeError("pywinauto is not available")

        from pywinauto import Application

        window_status = self.get_window_status_summary()
        if not window_status.get("window_found"):
            raise RuntimeError("WeChat window not found")

        hwnd = int(window_status["hwnd"])
        app = Application(backend="uia").connect(handle=hwnd)
        window = app.window(handle=hwnd)
        return {"app": app, "window": window, "hwnd": hwnd, "status": window_status}

    def _find_control_by_auto_id(self, window: Any, auto_id: str) -> Any | None:
        for ctrl in window.descendants():
            try:
                if ctrl.automation_id() == auto_id:
                    return ctrl
            except Exception:
                pass
        return None

    def _find_control_by_suffix(self, window: Any, suffix: str) -> Any | None:
        for ctrl in window.descendants():
            try:
                if ctrl.automation_id().endswith(suffix):
                    return ctrl
            except Exception:
                pass
        return None

    def _find_session_list(self, window: Any) -> Any | None:
        return self._find_control_by_auto_id(window, self.SESSION_LIST_ID)

    def _find_message_list(self, window: Any) -> Any | None:
        return self._find_control_by_auto_id(window, self.CHAT_MESSAGE_LIST_ID)

    def _find_input_field(self, window: Any) -> Any | None:
        return self._find_control_by_auto_id(window, self.CHAT_INPUT_FIELD_ID)

    def _find_current_chat_name(self, window: Any) -> str | None:
        ctrl = self._find_control_by_suffix(window, self.CURRENT_CHAT_NAME_LABEL_ID)
        return ctrl.window_text() if ctrl else None

    def _find_send_button(self, window: Any) -> Any | None:
        for ctrl in window.descendants():
            try:
                if ctrl.friendly_class_name() != "Button" or not ctrl.is_visible():
                    continue
                text = str(ctrl.window_text() or "").strip()
                if text == "发送" or text.startswith("发送("):
                    return ctrl
            except Exception:
                pass
        return None

    def _set_file_clipboard(self, file_path: Path) -> None:
        win32clipboard = self._dependency_loader("win32clipboard")

        path_bytes = (str(file_path.resolve()) + "\0\0").encode("utf-16-le")
        dropfiles_header = struct.pack("Iiiii", 20, 0, 0, 0, 1)
        data = dropfiles_header + path_bytes

        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32clipboard.CF_HDROP, data)
        finally:
            win32clipboard.CloseClipboard()

    def _click_control_center(self, control: Any) -> None:
        pyautogui = self._dependency_loader("pyautogui")
        rect = control.rectangle()
        center_x = (rect.left + rect.right) // 2
        center_y = (rect.top + rect.bottom) // 2
        pyautogui.click(center_x, center_y)

    def scan_visible_sessions(self) -> dict[str, Any]:
        try:
            ctx = self._get_wechat_window()
            window = ctx["window"]
        except RuntimeError as exc:
            return {"success": False, "error": str(exc), "sessions": []}

        session_list = self._find_session_list(window)
        if not session_list:
            return {"success": False, "error": "Session list not found", "sessions": []}

        sessions: list[dict[str, Any]] = []
        for ctrl in session_list.children():
            try:
                auto_id = ctrl.automation_id()
                if not auto_id or not auto_id.startswith(self.SESSION_ITEM_PREFIX):
                    continue

                title = ctrl.window_text()
                session_name = auto_id[len(self.SESSION_ITEM_PREFIX) :]
                unread_count = self._parse_unread_count(title)
                sessions.append(
                    {
                        "session_id": auto_id,
                        "session_name": session_name,
                        "title": title,
                        "unread_count": unread_count,
                        "has_unread": unread_count > 0,
                    }
                )
            except Exception:
                pass

        sessions.sort(key=lambda item: (-item["unread_count"], item["session_name"]))
        return {"success": True, "session_count": len(sessions), "sessions": sessions}

    def scan_sessions(self, max_scroll: int = 10) -> dict[str, Any]:
        try:
            ctx = self._get_wechat_window()
            window = ctx["window"]
        except RuntimeError as exc:
            return {"success": False, "error": str(exc), "sessions": []}

        session_list = self._find_session_list(window)
        if not session_list:
            return {"success": False, "error": "Session list not found", "sessions": []}

        sessions: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        for _ in range(max_scroll):
            for ctrl in session_list.children():
                try:
                    auto_id = ctrl.automation_id()
                    if not auto_id or not auto_id.startswith(self.SESSION_ITEM_PREFIX):
                        continue
                    if auto_id in seen_ids:
                        continue
                    seen_ids.add(auto_id)

                    title = ctrl.window_text()
                    session_name = auto_id[len(self.SESSION_ITEM_PREFIX) :]
                    unread_count = self._parse_unread_count(title)
                    sessions.append(
                        {
                            "session_id": auto_id,
                            "session_name": session_name,
                            "title": title,
                            "unread_count": unread_count,
                            "has_unread": unread_count > 0,
                        }
                    )
                except Exception:
                    pass

            self._scroll_session_list(session_list, direction="down")
            time.sleep(0.3)

        sessions.sort(key=lambda item: (-item["unread_count"], item["session_name"]))
        return {"success": True, "session_count": len(sessions), "sessions": sessions}

    def _parse_unread_count(self, title: str) -> int:
        match = re.search(r"\[(\d+)条\]", title)
        return int(match.group(1)) if match else 0

    def _scroll_session_list(self, session_list: Any, direction: str = "down") -> None:
        try:
            import pyautogui
            import win32api
            import win32con

            rect = session_list.rectangle()
            center_x = (rect.left + rect.right) // 2
            center_y = (rect.top + rect.bottom) // 2
            pyautogui.moveTo(center_x, center_y)
            time.sleep(0.2)
            wheel = -120 if direction == "down" else 120
            win32api.mouse_event(win32con.MOUSEEVENTF_WHEEL, center_x, center_y, wheel, 0)
        except Exception:
            pass

    def click_session(self, session_name: str) -> dict[str, Any]:
        try:
            import pyautogui
        except ImportError:
            return {"success": False, "error": "pyautogui not available"}

        try:
            ctx = self._get_wechat_window()
            window = ctx["window"]
        except RuntimeError as exc:
            return {"success": False, "error": str(exc)}

        current_chat_name = str(self._find_current_chat_name(window) or "").strip()
        if current_chat_name == session_name:
            return {
                "success": True,
                "session_name": session_name,
                "action": "already_selected",
            }

        target_id = f"{self.SESSION_ITEM_PREFIX}{session_name}"
        ctrl = self._find_control_by_auto_id(window, target_id)
        if not ctrl:
            return {"success": False, "error": f"Session '{session_name}' not found"}

        try:
            rect = ctrl.rectangle()
            center_x = (rect.left + rect.right) // 2
            center_y = (rect.top + rect.bottom) // 2
            pyautogui.click(center_x, center_y)
            time.sleep(1)
            return {
                "success": True,
                "session_name": session_name,
                "action": "clicked",
                "position": {"x": center_x, "y": center_y},
            }
        except Exception as exc:
            return {"success": False, "error": f"Click failed: {exc}"}

    def get_current_chat(self) -> dict[str, Any]:
        try:
            ctx = self._get_wechat_window()
            window = ctx["window"]
        except RuntimeError as exc:
            return {"success": False, "error": str(exc)}

        return {"success": True, "chat_name": self._find_current_chat_name(window)}

    def get_messages(
        self,
        *,
        include_timestamps: bool = False,
        last_n: int | None = None,
    ) -> dict[str, Any]:
        try:
            ctx = self._get_wechat_window()
            window = ctx["window"]
        except RuntimeError as exc:
            return {"success": False, "error": str(exc), "messages": []}

        msg_list = self._find_message_list(window)
        if not msg_list:
            return {"success": False, "error": "Message list not found", "messages": []}

        initial_visible_messages = self._read_visible_messages(
            msg_list,
            include_timestamps=include_timestamps,
        )
        messages = list(initial_visible_messages)

        restored_scroll_steps = 0
        stalled_rounds = 0
        try:
            while (
                last_n is not None
                and last_n > 0
                and len(messages) < last_n
                and restored_scroll_steps < self.MESSAGE_READ_MAX_SCROLLS
            ):
                scroll_result = self.scroll_message_list(direction="up", steps=self.MESSAGE_READ_SCROLL_STEPS)
                if not scroll_result.get("success"):
                    break
                restored_scroll_steps += self.MESSAGE_READ_SCROLL_STEPS

                refreshed_window = self._get_wechat_window()["window"]
                refreshed_list = self._find_message_list(refreshed_window)
                if not refreshed_list:
                    break

                older_messages = self._read_visible_messages(
                    refreshed_list,
                    include_timestamps=include_timestamps,
                )
                merged_messages = older_messages + compute_new_messages(older_messages, messages)
                if len(merged_messages) <= len(messages):
                    stalled_rounds += 1
                    if stalled_rounds >= self.MESSAGE_READ_MAX_STALLED_ROUNDS:
                        break
                    continue
                stalled_rounds = 0
                messages = merged_messages
        finally:
            if restored_scroll_steps > 0:
                self._restore_message_list_to_initial_bottom(
                    initial_visible_messages=initial_visible_messages,
                    include_timestamps=include_timestamps,
                    initial_restore_steps=restored_scroll_steps,
                )

        if last_n is not None and last_n > 0:
            messages = messages[-last_n:]

        return {"success": True, "message_count": len(messages), "messages": messages}

    def _read_visible_messages(
        self,
        msg_list: Any,
        *,
        include_timestamps: bool,
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        for index, item in enumerate(msg_list.children()):
            try:
                title = item.window_text()
                if not title or len(title.strip()) < 1:
                    continue
                msg_type = self._parse_message_type(title)
                if msg_type == MessageType.TIMESTAMP.value and not include_timestamps:
                    continue
                messages.append(
                    {
                        "index": index,
                        "title": title.strip(),
                        "type": msg_type,
                        "sender_name": None,
                        "is_image": msg_type == MessageType.IMAGE.value,
                        "is_file": msg_type == MessageType.FILE.value,
                        "is_text": msg_type == MessageType.TEXT.value,
                    }
                )
            except Exception:
                pass
        return messages

    def _restore_message_list_to_initial_bottom(
        self,
        *,
        initial_visible_messages: list[dict[str, Any]],
        include_timestamps: bool,
        initial_restore_steps: int,
    ) -> None:
        self.scroll_message_list(direction="down", steps=initial_restore_steps)

        target_signature = self._message_signature(initial_visible_messages)
        stalled_rounds = 0
        previous_signature: tuple[str, ...] | None = None
        for _ in range(self.MESSAGE_RESTORE_MAX_ATTEMPTS):
            current_messages = self._read_current_visible_messages(include_timestamps=include_timestamps)
            current_signature = self._message_signature(current_messages)
            if current_signature == target_signature:
                return
            if previous_signature == current_signature:
                stalled_rounds += 1
                if stalled_rounds >= self.MESSAGE_RESTORE_MAX_STALLED_ROUNDS:
                    return
            else:
                stalled_rounds = 0
            previous_signature = current_signature

            scroll_result = self.scroll_message_list(direction="down", steps=self.MESSAGE_READ_SCROLL_STEPS)
            if not scroll_result.get("success"):
                return

    def _read_current_visible_messages(self, *, include_timestamps: bool) -> list[dict[str, Any]]:
        ctx = self._get_wechat_window()
        window = ctx["window"]
        msg_list = self._find_message_list(window)
        if not msg_list:
            return []
        return self._read_visible_messages(msg_list, include_timestamps=include_timestamps)

    @staticmethod
    def _message_signature(messages: list[dict[str, Any]]) -> tuple[str, ...]:
        return tuple(f"{message.get('type')}|{message.get('title')}" for message in messages)

    def _parse_message_type(self, title: str) -> str:
        title_stripped = title.strip()
        if title_stripped == "图片":
            return MessageType.IMAGE.value
        if title_stripped.startswith("文件\n") or title_stripped.startswith("文件 "):
            return MessageType.FILE.value
        if re.match(r"^(星期[一二三四五六日]|昨天|今天)\s+\d{1,2}:\d{2}", title_stripped):
            return MessageType.TIMESTAMP.value
        if re.match(r"^\d{1,2}:\d{2}$", title_stripped):
            return MessageType.TIMESTAMP.value
        return MessageType.TEXT.value

    def _select_save_as_by_keyboard(
        self,
        *,
        press_fn: Callable[[str], None],
        sleep_fn: Callable[[float], None] = time.sleep,
        down_steps: int | None = None,
    ) -> None:
        steps = self.SAVE_AS_MENU_DOWN_STEPS if down_steps is None else max(down_steps, 0)
        for _ in range(steps):
            press_fn("down")
            sleep_fn(0.1)
        press_fn("enter")
        sleep_fn(1.2)

    def _find_dialog_filename_input(self, dialog: Any) -> Any | None:
        candidates: list[tuple[int, Any]] = []
        for ctrl in dialog.descendants():
            try:
                if ctrl.friendly_class_name() != "Edit" or not ctrl.is_visible():
                    continue
                rect = ctrl.rectangle()
                if rect.top < 300:
                    continue
                candidates.append((rect.top, ctrl))
            except Exception:
                pass
        candidates.sort(key=lambda item: item[0])
        return candidates[0][1] if candidates else None

    def _find_dialog_address_bar_input(self, dialog: Any) -> Any | None:
        candidates: list[tuple[int, int, Any]] = []
        for ctrl in dialog.descendants():
            try:
                if ctrl.friendly_class_name() != "Edit" or not ctrl.is_visible():
                    continue
                rect = ctrl.rectangle()
                width = rect.right - rect.left
                if rect.top > 220 or width < 280:
                    continue
                candidates.append((rect.top, -width, ctrl))
            except Exception:
                pass
        candidates.sort(key=lambda item: (item[0], item[1]))
        return candidates[0][2] if candidates else None

    def _find_focused_dialog_edit(self, dialog: Any) -> Any | None:
        for ctrl in dialog.descendants():
            try:
                if ctrl.friendly_class_name() != "Edit" or not ctrl.is_visible():
                    continue
                if ctrl.has_keyboard_focus():
                    return ctrl
            except Exception:
                pass
        return None

    def _set_edit_text_direct(
        self,
        control: Any,
        *,
        value: str,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> bool:
        setter = getattr(control, "set_edit_text", None) or getattr(control, "set_text", None)
        if setter is not None:
            setter(value)
            sleep_fn(0.2)
            return True

        try:
            iface_value = getattr(control.element_info, "iface_value", None)
            if iface_value is not None:
                iface_value.SetValue(value)
                sleep_fn(0.2)
                return True
        except Exception:
            pass

        return False

    def _find_save_button(self, dialog: Any) -> Any | None:
        for ctrl in dialog.descendants():
            try:
                if ctrl.friendly_class_name() != "Button" or not ctrl.is_visible():
                    continue
                if "保存" in str(ctrl.window_text() or ""):
                    return ctrl
            except Exception:
                pass
        return None

    def _dialog_looks_like_save_dialog(self, dialog: Any) -> bool:
        try:
            has_filename_input = self._find_dialog_filename_input(dialog) is not None
            has_address_bar = self._find_dialog_address_bar_input(dialog) is not None
            has_save_button = self._find_save_button(dialog) is not None
            return (has_filename_input or has_address_bar) and has_save_button
        except Exception:
            return False

    def _fill_save_dialog_input(
        self,
        control: Any,
        *,
        value: str,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        setter = getattr(control, "set_edit_text", None) or getattr(control, "set_text", None)
        if setter is None:
            raise RuntimeError("Save dialog input control does not support text entry")
        setter("")
        sleep_fn(0.2)
        setter(value)
        sleep_fn(0.3)

    def _locate_save_dialog(
        self,
        *,
        timeout_seconds: float = 5.0,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Any | None:
        from pywinauto import Desktop

        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            desktop = Desktop(backend="uia")
            for window in desktop.windows():
                try:
                    title = str(window.window_text() or "")
                    if "另存为" in title or "保存" in title or self._dialog_looks_like_save_dialog(window):
                        return window
                except Exception:
                    pass
            sleep_fn(0.2)
        return None

    def _click_dialog_button(
        self,
        dialog: Any,
        *,
        labels: tuple[str, ...],
    ) -> bool:
        for ctrl in dialog.descendants():
            try:
                if ctrl.friendly_class_name() != "Button" or not ctrl.is_visible():
                    continue
                if ctrl.window_text() in labels:
                    ctrl.click_input()
                    return True
            except Exception:
                pass
        return False

    def _prepare_save_dialog_destination(
        self,
        dialog: Any,
        *,
        filename: str,
        directory: Path,
        hotkey_fn: Callable[..., None],
        press_fn: Callable[[str], None],
        sleep_fn: Callable[[float], None] = time.sleep,
        refresh_dialog_fn: Callable[[], Any | None] | None = None,
    ) -> None:
        hotkey_fn("alt", "n")
        sleep_fn(0.2)
        filename_input = self._find_focused_dialog_edit(dialog) or self._find_dialog_filename_input(dialog)
        if filename_input is None:
            raise RuntimeError("Could not locate the filename input after Alt+N")
        if not self._set_edit_text_direct(filename_input, value=filename, sleep_fn=sleep_fn):
            self._fill_save_dialog_input(filename_input, value=filename, sleep_fn=sleep_fn)

        hotkey_fn("alt", "d")
        sleep_fn(0.2)
        address_input = self._find_focused_dialog_edit(dialog) or self._find_dialog_address_bar_input(dialog)
        if address_input is None:
            raise RuntimeError("Could not locate the address bar input after Alt+D")
        directory_text = str(directory.resolve())
        if not self._set_edit_text_direct(address_input, value=directory_text, sleep_fn=sleep_fn):
            self._fill_save_dialog_input(address_input, value=directory_text, sleep_fn=sleep_fn)

        press_fn("enter")
        sleep_fn(1.2)

        refreshed_dialog = refresh_dialog_fn() if refresh_dialog_fn is not None else dialog
        if refreshed_dialog is None:
            refreshed_dialog = dialog

        hotkey_fn("alt", "s")
        sleep_fn(1.5)

    def find_image_items(self) -> dict[str, Any]:
        try:
            ctx = self._get_wechat_window()
            window = ctx["window"]
        except RuntimeError as exc:
            return {"success": False, "error": str(exc), "images": []}

        msg_list = self._find_message_list(window)
        if not msg_list:
            return {"success": False, "error": "Message list not found", "images": []}

        images: list[dict[str, Any]] = []
        for index, item in enumerate(msg_list.children()):
            try:
                title = item.window_text().strip()
                if title != "图片":
                    continue
                rect = item.rectangle()
                width = rect.right - rect.left
                images.append(
                    {
                        "index": index,
                        "title": title,
                        "rect": {
                            "left": rect.left,
                            "top": rect.top,
                            "right": rect.right,
                            "bottom": rect.bottom,
                        },
                        "width": width,
                        "click_x": rect.left + int(width * 0.10),
                        "alt_click_x": rect.right - int(width * 0.10),
                        "click_y": (rect.top + rect.bottom) // 2,
                    }
                )
            except Exception:
                pass

        return {"success": True, "image_count": len(images), "images": images}

    def _image_click_candidates(self, image_info: dict[str, Any]) -> list[tuple[int, int]]:
        click_y = int(image_info["click_y"])
        candidates: list[tuple[int, int]] = []
        primary_x = int(image_info["click_x"])
        candidates.append((primary_x, click_y))
        alt_click_x = image_info.get("alt_click_x")
        if alt_click_x is not None:
            alt_x = int(alt_click_x)
            if alt_x != primary_x:
                candidates.append((alt_x, click_y))
        return candidates

    def download_image(self, image_info: dict[str, Any], filename: str | None = None) -> dict[str, Any]:
        try:
            import pyautogui
        except ImportError as exc:
            return {"success": False, "error": f"Required module not available: {exc}"}

        try:
            self._get_wechat_window()
        except RuntimeError as exc:
            return {"success": False, "error": str(exc)}

        if not filename:
            timestamp = time.strftime("%Y%m%d_%H%M%S")
            filename = f"image_{timestamp}_{hash(str(image_info)) % 10000:04d}.png"

        self._save_dir.mkdir(parents=True, exist_ok=True)
        full_path = self._save_dir / filename

        try:
            dialog = None
            click_candidates = self._image_click_candidates(image_info)
            for click_x, click_y in click_candidates:
                pyautogui.rightClick(click_x, click_y)
                time.sleep(1)
                self._select_save_as_by_keyboard(press_fn=pyautogui.press)
                dialog = self._locate_save_dialog(timeout_seconds=2.0)
                if dialog is not None:
                    break
                try:
                    pyautogui.click(click_x, click_y)
                except Exception:
                    pass
                time.sleep(0.4)
            if dialog is None:
                return {"success": False, "error": "Save dialog not found"}

            self._prepare_save_dialog_destination(
                dialog,
                filename=filename,
                directory=full_path.parent,
                hotkey_fn=pyautogui.hotkey,
                press_fn=pyautogui.press,
                refresh_dialog_fn=lambda: self._locate_save_dialog(timeout_seconds=1.0),
            )

            confirm_dialog = self._locate_save_dialog(timeout_seconds=1.0)
            if confirm_dialog is not None:
                if self._click_dialog_button(confirm_dialog, labels=("是(Y)", "是")):
                    time.sleep(0.5)

            if full_path.exists():
                return {
                    "success": True,
                    "path": str(full_path),
                    "filename": filename,
                    "size": full_path.stat().st_size,
                }

            desktop_path = Path.home() / "Desktop" / filename
            if desktop_path.exists():
                shutil.move(str(desktop_path), str(full_path))
                return {
                    "success": True,
                    "path": str(full_path),
                    "filename": filename,
                    "size": full_path.stat().st_size,
                    "note": "Moved from desktop",
                }

            return {"success": False, "error": "File not found after save"}
        except Exception as exc:
            return {"success": False, "error": f"Download failed: {exc}"}

    def download_all_images(self) -> dict[str, Any]:
        result = self.find_image_items()
        if not result["success"]:
            return result

        images = result["images"]
        if not images:
            return {"success": True, "downloaded": 0, "results": []}

        results: list[dict[str, Any]] = []
        downloaded = 0
        for img_info in images:
            timestamp = time.strftime("%Y%m%d_%H%M%S")
            filename = f"image_{timestamp}_{downloaded + 1:03d}.png"
            dl_result = self.download_image(img_info, filename)
            results.append(dl_result)
            if dl_result["success"]:
                downloaded += 1
            time.sleep(1)

        return {"success": True, "total": len(images), "downloaded": downloaded, "results": results}

    def send_text(self, text: str, *, session_name: str | None = None) -> dict[str, Any]:
        try:
            ctx = self._get_wechat_window()
            window = ctx["window"]
        except RuntimeError as exc:
            return {"success": False, "error": str(exc)}

        if session_name:
            click_result = self.click_session(session_name)
            if not click_result["success"]:
                return {"success": False, "error": f"Failed to switch session: {click_result['error']}"}
            time.sleep(1)
            ctx = self._get_wechat_window()
            window = ctx["window"]

        input_field = self._find_input_field(window)
        if not input_field:
            return {"success": False, "error": "Input field not found"}

        try:
            input_field.click_input()
            time.sleep(0.3)
            input_field.set_text(text)
            time.sleep(0.3)
            input_field.type_keys("{ENTER}")
            time.sleep(0.5)
            return {"success": True, "action": "sent", "text": text}
        except Exception as exc:
            return {"success": False, "error": f"Send failed: {exc}"}

    def send_file(self, file_path: str | Path, *, session_name: str | None = None) -> dict[str, Any]:
        try:
            import pyautogui
            import win32clipboard
        except ImportError as exc:
            return {"success": False, "error": f"Required module not available: {exc}"}

        try:
            ctx = self._get_wechat_window()
            window = ctx["window"]
        except RuntimeError as exc:
            return {"success": False, "error": str(exc)}

        if session_name:
            click_result = self.click_session(session_name)
            if not click_result["success"]:
                return {"success": False, "error": f"Failed to switch session: {click_result['error']}"}
            time.sleep(1)
            ctx = self._get_wechat_window()
            window = ctx["window"]

        resolved_path = Path(file_path).resolve()
        if not resolved_path.exists():
            return {"success": False, "error": f"File not found: {resolved_path}"}

        try:
            self._set_file_clipboard(resolved_path)
            time.sleep(0.2)
            try:
                window.set_focus()
            except Exception:
                pass
            time.sleep(0.3)
            window.type_keys("^v")
            time.sleep(1.2)
            send_button = self._find_send_button(window)
            if send_button is not None:
                self._click_control_center(send_button)
            else:
                window.type_keys("{ENTER}")
            time.sleep(0.5)
            return {
                "success": True,
                "action": "sent",
                "file_path": str(resolved_path),
                "filename": resolved_path.name,
            }
        except Exception as exc:
            return {"success": False, "error": f"Send file failed: {exc}"}

    def detect_unread_sessions(self) -> dict[str, Any]:
        result = self.scan_sessions(max_scroll=10)
        if not result["success"]:
            return result

        unread_sessions = [item for item in result["sessions"] if item["has_unread"]]
        total_unread = sum(item["unread_count"] for item in unread_sessions)
        return {
            "success": True,
            "unread_count": len(unread_sessions),
            "total_messages": total_unread,
            "sessions": unread_sessions,
        }

    def scroll_message_list(self, direction: str = "up", steps: int = 3) -> dict[str, Any]:
        try:
            import pyautogui
            import win32api
            import win32con

            ctx = self._get_wechat_window()
            window = ctx["window"]
        except (RuntimeError, ImportError) as exc:
            return {"success": False, "error": str(exc)}

        msg_list = self._find_message_list(window)
        if not msg_list:
            return {"success": False, "error": "Message list not found"}

        try:
            rect = msg_list.rectangle()
            center_x = (rect.left + rect.right) // 2
            center_y = (rect.top + rect.bottom) // 2
            pyautogui.moveTo(center_x, center_y)
            time.sleep(0.3)
            wheel = 120 if direction == "up" else -120
            for _ in range(steps):
                win32api.mouse_event(win32con.MOUSEEVENTF_WHEEL, center_x, center_y, wheel, 0)
                time.sleep(0.3)
            time.sleep(0.5)
            return {"success": True, "action": "scrolled", "direction": direction, "steps": steps}
        except Exception as exc:
            return {"success": False, "error": f"Scroll failed: {exc}"}

    def capture_screenshot(self, output_path: str | Path | None = None) -> dict[str, Any]:
        try:
            from PIL import ImageGrab
        except ImportError:
            return {"success": False, "error": "Pillow not available"}

        status = self.get_window_status_summary()
        if not status.get("window_found"):
            return {"success": False, "error": "Window not found"}

        destination = Path(output_path) if output_path else self._screenshot_dir / "latest-window.png"
        destination.parent.mkdir(parents=True, exist_ok=True)

        try:
            bounds = status["bounds"]
            image = ImageGrab.grab(
                bbox=(bounds["left"], bounds["top"], bounds["right"], bounds["bottom"]),
                all_screens=True,
            )
            image.save(destination)
            return {
                "success": True,
                "path": str(destination),
                "size": {"width": bounds["width"], "height": bounds["height"]},
            }
        except Exception as exc:
            return {"success": False, "error": f"Screenshot failed: {exc}"}

    def get_image_hash(self, image_path: str | Path) -> str:
        with open(image_path, "rb") as file_obj:
            return hashlib.md5(file_obj.read()).hexdigest()

    def should_download(self, group_name: str, image_path: str | Path) -> bool:
        img_hash = self.get_image_hash(image_path)
        bucket = self._downloaded_hashes.setdefault(group_name, set())
        if img_hash in bucket:
            return False
        bucket.add(img_hash)
        return True

    def collect_live_snapshot_bundle(
        self,
        *,
        capture_output_path: str | Path | None = None,
        group_id: str = "wechat_live_default",
    ) -> dict[str, Any]:
        window_status = self.get_window_status_summary(live_probe=True)
        if not window_status.get("window_found"):
            return {
                "status": "window_not_found",
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "window_status": window_status,
            }

        screenshot_path = capture_output_path or self._screenshot_dir / "latest-window.png"
        screenshot_result = self.capture_screenshot(screenshot_path)

        messages_result = self.get_messages()
        message_lines = [
            message["title"]
            for message in messages_result.get("messages", [])
            if message["type"] == MessageType.TEXT.value
        ]
        images_result = self.find_image_items()

        stable_text = "\n".join(message_lines)
        message_hash = hashlib.sha1(
            json.dumps({"text": stable_text}, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()

        media_candidates = [
            {
                "candidate_type": "image",
                "index": img["index"],
                "click_x": img["click_x"],
                "click_y": img["click_y"],
            }
            for img in images_result.get("images", [])
        ]

        live_message_records = []
        captured_at = datetime.now(timezone.utc)
        for index, line in enumerate(message_lines):
            hash_value = hashlib.sha1(
                json.dumps(
                    {"group_id": group_id, "text": line, "index": index},
                    ensure_ascii=False,
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()
            live_message_records.append(
                {
                    "event_id": f"wechat_evt_{hash_value[:16]}",
                    "hash": hash_value,
                    "group_id": group_id,
                    "sender_name": None,
                    "message_type": MessageType.TEXT.value,
                    "text": line,
                    "media_path": None,
                    "event_time": captured_at.isoformat(),
                }
            )

        return {
            "status": "window_detected",
            "captured_at": captured_at.isoformat(),
            "window_status": window_status,
            "window_screenshot": screenshot_result,
            "message_text_collection": {
                "collected": bool(message_lines),
                "status": "collected" if message_lines else "empty",
                "texts": message_lines,
            },
            "message_change": {"current_hash": message_hash, "changed": True},
            "intent_input": {
                "message_lines": message_lines,
                "message_region_image_path": str(screenshot_path) if screenshot_result["success"] else None,
            },
            "media_candidates": media_candidates,
            "live_message_records": live_message_records,
        }

    def capability_summary(self) -> dict[str, Any]:
        window_status = self.get_window_status_summary(live_probe=False)
        dependencies = self.dependency_summary()
        return {
            "name": self.adapter_name,
            "configured": True,
            "status": "foundation_ready",
            "details": (
                "WeChat desktop adapter with UIA controls. Supports session scanning, "
                "message reading, image download, text/file sending, and unread detection."
            ),
            "window_status": window_status,
            "dependencies": dependencies,
            "features": [
                "session_scan",
                "session_click",
                "message_read",
                "image_download",
                "text_send",
                "file_send",
                "unread_detect",
                "message_scroll",
                "screenshot",
            ],
        }
