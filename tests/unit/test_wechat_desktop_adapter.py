from __future__ import annotations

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
