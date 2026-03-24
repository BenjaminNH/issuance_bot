from __future__ import annotations

from pathlib import Path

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
