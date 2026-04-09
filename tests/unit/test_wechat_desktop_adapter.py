from __future__ import annotations

from pathlib import Path
import struct

from issuance_bot.adapters.channel.wechat_desktop import WeChatDesktopAdapter
from issuance_bot.domain.enums import MessageType


def test_parse_message_type_supports_core_wechat_shapes() -> None:
    adapter = WeChatDesktopAdapter(
        dependency_loader=lambda _: None,
        window_enumerator=lambda: [],
    )

    assert adapter._parse_message_type("图片") == MessageType.IMAGE.value
    assert adapter._parse_message_type("文件\n保单.pdf") == MessageType.FILE.value
    assert adapter._parse_message_type("昨天 09:30") == MessageType.TIMESTAMP.value
    assert adapter._parse_message_type("需要出单") == MessageType.TEXT.value


def test_parse_unread_count_reads_bracket_format() -> None:
    adapter = WeChatDesktopAdapter(
        dependency_loader=lambda _: None,
        window_enumerator=lambda: [],
    )

    assert adapter._parse_unread_count("[13条] Ft闰土（售前）: [图片]") == 13
    assert adapter._parse_unread_count("没有未读") == 0


def test_select_save_as_by_keyboard_uses_three_down_steps_by_default() -> None:
    pressed: list[str] = []
    adapter = WeChatDesktopAdapter(
        dependency_loader=lambda _: None,
        window_enumerator=lambda: [],
    )

    adapter._select_save_as_by_keyboard(
        press_fn=lambda key: pressed.append(key),
        sleep_fn=lambda _: None,
    )

    assert pressed == ["down", "down", "down", "enter"]


class _Rect:
    def __init__(self, *, left: int = 0, top: int, right: int = 100, bottom: int) -> None:
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom


class _EditControl:
    def __init__(
        self,
        *,
        left: int = 0,
        top: int,
        right: int = 100,
        bottom: int,
        visible: bool = True,
        focused: bool = False,
    ) -> None:
        self.values: list[str] = []
        self._rect = _Rect(left=left, top=top, right=right, bottom=bottom)
        self._visible = visible
        self._focused = focused

    def friendly_class_name(self) -> str:
        return "Edit"

    def is_visible(self) -> bool:
        return self._visible

    def has_keyboard_focus(self) -> bool:
        return self._focused

    def rectangle(self) -> _Rect:
        return self._rect

    def set_edit_text(self, value: str) -> None:
        self.values.append(value)


class _ButtonControl:
    def __init__(self, *, text: str, visible: bool = True) -> None:
        self._text = text
        self._visible = visible

    def friendly_class_name(self) -> str:
        return "Button"

    def is_visible(self) -> bool:
        return self._visible

    def window_text(self) -> str:
        return self._text

    def click_input(self) -> None:
        return None


class _Dialog:
    def __init__(self, *controls: object) -> None:
        self._controls = list(controls)
        self._rect = _Rect(top=100, bottom=700)

    def descendants(self) -> list[object]:
        return self._controls

    def rectangle(self) -> _Rect:
        return self._rect


def test_find_dialog_filename_input_prefers_lower_visible_edit_control() -> None:
    adapter = WeChatDesktopAdapter(
        dependency_loader=lambda _: None,
        window_enumerator=lambda: [],
    )
    address_bar = _EditControl(top=120, bottom=160)
    filename_input = _EditControl(top=580, bottom=620)
    dialog = _Dialog(address_bar, filename_input)

    selected = adapter._find_dialog_filename_input(dialog)

    assert selected is filename_input


def test_find_dialog_address_bar_input_prefers_upper_wide_edit_control() -> None:
    adapter = WeChatDesktopAdapter(
        dependency_loader=lambda _: None,
        window_enumerator=lambda: [],
    )
    narrow_edit = _EditControl(left=100, top=120, right=260, bottom=160)
    address_bar = _EditControl(left=180, top=110, right=760, bottom=150)
    filename_input = _EditControl(left=200, top=580, right=900, bottom=620)
    dialog = _Dialog(narrow_edit, address_bar, filename_input)

    selected = adapter._find_dialog_address_bar_input(dialog)

    assert selected is address_bar


def test_find_focused_dialog_edit_returns_focused_edit() -> None:
    adapter = WeChatDesktopAdapter(
        dependency_loader=lambda _: None,
        window_enumerator=lambda: [],
    )
    address_bar = _EditControl(top=120, bottom=160)
    filename_input = _EditControl(top=580, bottom=620, focused=True)
    dialog = _Dialog(address_bar, filename_input)

    selected = adapter._find_focused_dialog_edit(dialog)

    assert selected is filename_input


def test_dialog_looks_like_save_dialog_when_title_is_generic() -> None:
    adapter = WeChatDesktopAdapter(
        dependency_loader=lambda _: None,
        window_enumerator=lambda: [],
    )
    address_bar = _EditControl(left=180, top=110, right=760, bottom=150)
    filename_input = _EditControl(left=200, top=580, right=900, bottom=620)
    save_button = _ButtonControl(text="保存(S)")
    dialog = _Dialog(address_bar, filename_input, save_button)

    assert adapter._dialog_looks_like_save_dialog(dialog) is True


def test_fill_save_dialog_prefers_absolute_target_path(tmp_path: Path) -> None:
    adapter = WeChatDesktopAdapter(
        dependency_loader=lambda _: None,
        window_enumerator=lambda: [],
    )
    filename_input = _EditControl(top=580, bottom=620)
    target_path = tmp_path / "nested" / "policy-image.jpg"

    adapter._fill_save_dialog_input(
        filename_input,
        value=str(target_path.resolve()),
        sleep_fn=lambda _: None,
    )

    assert filename_input.values == ["", str(target_path.resolve())]


def test_prepare_save_dialog_destination_uses_filename_then_directory_then_save(tmp_path: Path) -> None:
    pressed: list[str] = []
    hotkeys: list[tuple[str, ...]] = []
    adapter = WeChatDesktopAdapter(
        dependency_loader=lambda _: None,
        window_enumerator=lambda: [],
    )
    address_bar = _EditControl(left=180, top=110, right=760, bottom=150)
    filename_input = _EditControl(left=200, top=580, right=900, bottom=620)
    dialog = _Dialog(address_bar, filename_input)
    target_dir = tmp_path / "save-target"

    adapter._prepare_save_dialog_destination(
        dialog,
        filename="policy-image.jpg",
        directory=target_dir,
        hotkey_fn=lambda *keys: hotkeys.append(tuple(keys)),
        press_fn=lambda key: pressed.append(key),
        sleep_fn=lambda _: None,
        refresh_dialog_fn=lambda: dialog,
    )

    assert hotkeys == [("alt", "n"), ("alt", "d"), ("alt", "s")]
    assert pressed == ["enter"]
    assert filename_input.values == ["policy-image.jpg"]
    assert address_bar.values == [str(target_dir.resolve())]


def test_image_click_candidates_include_left_then_right_fallback() -> None:
    adapter = WeChatDesktopAdapter(
        dependency_loader=lambda _: None,
        window_enumerator=lambda: [],
    )

    candidates = adapter._image_click_candidates(
        {
            "click_x": 120,
            "alt_click_x": 880,
            "click_y": 360,
        }
    )

    assert candidates == [(120, 360), (880, 360)]


class _FakeSendButton:
    def __init__(self, text: str = "发送") -> None:
        self._text = text
        self.clicked = False
        self._rect = _Rect(left=0, top=0, right=100, bottom=24)

    def friendly_class_name(self) -> str:
        return "Button"

    def is_visible(self) -> bool:
        return True

    def window_text(self) -> str:
        return self._text

    def click_input(self) -> None:
        self.clicked = True

    def rectangle(self) -> _Rect:
        return self._rect


class _FakeInputField:
    def __init__(self) -> None:
        self.clicked = False

    def click_input(self) -> None:
        self.clicked = True


class _FakeWindow:
    def __init__(self, controls: list[object]) -> None:
        self._controls = controls
        self.focused = False
        self.typed_keys: list[str] = []

    def descendants(self) -> list[object]:
        return list(self._controls)

    def set_focus(self) -> None:
        self.focused = True

    def type_keys(self, keys: str) -> None:
        self.typed_keys.append(keys)


class _FakeClipboard:
    CF_HDROP = 15

    def __init__(self) -> None:
        self.opened = False
        self.cleared = False
        self.records: list[tuple[int, bytes]] = []

    def OpenClipboard(self) -> None:
        self.opened = True

    def EmptyClipboard(self) -> None:
        self.cleared = True

    def SetClipboardData(self, fmt: int, data: bytes) -> None:
        self.records.append((fmt, data))

    def CloseClipboard(self) -> None:
        self.opened = False


class _FakePyAutoGui:
    def __init__(self) -> None:
        self.clicks: list[tuple[int, int]] = []

    def click(self, x: int, y: int) -> None:
        self.clicks.append((x, y))


class _FakeMessageItem:
    def __init__(self, title: str) -> None:
        self._title = title

    def window_text(self) -> str:
        return self._title


class _ScrollableMessageList:
    def __init__(self, batches: list[list[str]], *, position: int) -> None:
        self.batches = batches
        self.position = position

    def children(self) -> list[_FakeMessageItem]:
        return [_FakeMessageItem(title) for title in self.batches[self.position]]


def test_set_file_clipboard_writes_cfhdrop_payload(tmp_path: Path) -> None:
    fake_clipboard = _FakeClipboard()
    adapter = WeChatDesktopAdapter(
        dependency_loader=lambda name: fake_clipboard if name == "win32clipboard" else None,
        window_enumerator=lambda: [],
    )
    target = tmp_path / "payment-qr-share.png"
    target.write_bytes(b"img")

    adapter._set_file_clipboard(target)

    assert fake_clipboard.cleared is True
    assert len(fake_clipboard.records) == 1
    fmt, payload = fake_clipboard.records[0]
    assert fmt == fake_clipboard.CF_HDROP
    assert struct.unpack("Iiiii", payload[:20]) == (20, 0, 0, 0, 1)
    assert str(target.resolve()).encode("utf-16-le") in payload


def test_find_send_button_matches_plain_and_shortcut_labels() -> None:
    plain = _FakeSendButton("发送")
    shortcut = _FakeSendButton("发送(S)")
    adapter = WeChatDesktopAdapter(
        dependency_loader=lambda _: None,
        window_enumerator=lambda: [],
    )
    window = _FakeWindow([shortcut])

    assert adapter._find_send_button(window) is shortcut
    assert adapter._find_send_button(_FakeWindow([plain])) is plain


def test_send_file_uses_window_paste_then_clicks_send_button(tmp_path: Path) -> None:
    fake_clipboard = _FakeClipboard()
    fake_pyautogui = _FakePyAutoGui()
    send_button = _FakeSendButton("发送")
    window = _FakeWindow([send_button])
    target = tmp_path / "payment-qr-share.png"
    target.write_bytes(b"img")

    adapter = WeChatDesktopAdapter(
        dependency_loader=lambda name: fake_clipboard if name == "win32clipboard" else fake_pyautogui if name == "pyautogui" else None,
        window_enumerator=lambda: [],
    )
    adapter._get_wechat_window = lambda: {"window": window}  # type: ignore[method-assign]

    result = adapter.send_file(target)

    assert result["success"] is True
    assert window.focused is True
    assert window.typed_keys == ["^v"]
    assert fake_pyautogui.clicks == [(50, 12)]


def test_get_messages_scrolls_for_older_unread_messages_when_visible_items_are_insufficient() -> None:
    adapter = WeChatDesktopAdapter(
        dependency_loader=lambda _: None,
        window_enumerator=lambda: [],
    )
    message_list = _ScrollableMessageList(
        [
            ["1", "2", "3", "4", "5", "6"],
            ["3", "4", "5", "6", "7", "8"],
        ],
        position=1,
    )
    scroll_calls: list[tuple[str, int]] = []

    adapter._get_wechat_window = lambda: {"window": object()}  # type: ignore[method-assign]
    adapter._find_message_list = lambda _: message_list  # type: ignore[method-assign]

    def _fake_scroll_message_list(direction: str = "up", steps: int = 3) -> dict[str, object]:
        scroll_calls.append((direction, steps))
        if direction == "up":
            message_list.position = max(0, message_list.position - 1)
        else:
            message_list.position = min(len(message_list.batches) - 1, message_list.position + 1)
        return {"success": True}

    adapter.scroll_message_list = _fake_scroll_message_list  # type: ignore[method-assign]

    result = adapter.get_messages(last_n=8)

    assert result["success"] is True
    assert [message["title"] for message in result["messages"]] == ["1", "2", "3", "4", "5", "6", "7", "8"]
    assert scroll_calls == [("up", adapter.MESSAGE_READ_SCROLL_STEPS), ("down", adapter.MESSAGE_READ_SCROLL_STEPS)]


def test_get_messages_does_not_stop_after_a_single_no_growth_scroll_round() -> None:
    adapter = WeChatDesktopAdapter(
        dependency_loader=lambda _: None,
        window_enumerator=lambda: [],
    )
    message_list = _ScrollableMessageList(
        [
            ["1", "2", "3", "4"],
            ["2", "3", "4"],
            ["2", "3", "4"],
        ],
        position=2,
    )
    scroll_calls: list[tuple[str, int]] = []

    adapter._get_wechat_window = lambda: {"window": object()}  # type: ignore[method-assign]
    adapter._find_message_list = lambda _: message_list  # type: ignore[method-assign]

    def _fake_scroll_message_list(direction: str = "up", steps: int = 3) -> dict[str, object]:
        scroll_calls.append((direction, steps))
        if direction == "up":
            message_list.position = max(0, message_list.position - 1)
        else:
            message_list.position = min(len(message_list.batches) - 1, message_list.position + 1)
        return {"success": True}

    adapter.scroll_message_list = _fake_scroll_message_list  # type: ignore[method-assign]

    result = adapter.get_messages(last_n=4)

    assert result["success"] is True
    assert [message["title"] for message in result["messages"]] == ["1", "2", "3", "4"]
    assert scroll_calls == [
        ("up", adapter.MESSAGE_READ_SCROLL_STEPS),
        ("up", adapter.MESSAGE_READ_SCROLL_STEPS),
        ("down", adapter.MESSAGE_READ_SCROLL_STEPS * 2),
    ]


def test_get_messages_restores_to_initial_bottom_window_when_equal_scroll_down_is_not_enough() -> None:
    adapter = WeChatDesktopAdapter(
        dependency_loader=lambda _: None,
        window_enumerator=lambda: [],
    )
    message_list = _ScrollableMessageList(
        [
            ["1", "2", "3"],
            ["2", "3"],
        ],
        position=1,
    )
    scroll_calls: list[tuple[str, int]] = []
    delayed_down_restore = {"pending": True}

    adapter._get_wechat_window = lambda: {"window": object()}  # type: ignore[method-assign]
    adapter._find_message_list = lambda _: message_list  # type: ignore[method-assign]

    def _fake_scroll_message_list(direction: str = "up", steps: int = 3) -> dict[str, object]:
        scroll_calls.append((direction, steps))
        if direction == "up":
            message_list.position = max(0, message_list.position - 1)
        else:
            if delayed_down_restore["pending"]:
                delayed_down_restore["pending"] = False
            else:
                message_list.position = min(len(message_list.batches) - 1, message_list.position + 1)
        return {"success": True}

    adapter.scroll_message_list = _fake_scroll_message_list  # type: ignore[method-assign]

    result = adapter.get_messages(last_n=3)

    assert result["success"] is True
    assert [message["title"] for message in result["messages"]] == ["1", "2", "3"]
    assert message_list.position == 1
    assert scroll_calls == [
        ("up", adapter.MESSAGE_READ_SCROLL_STEPS),
        ("down", adapter.MESSAGE_READ_SCROLL_STEPS),
        ("down", adapter.MESSAGE_READ_SCROLL_STEPS),
    ]
