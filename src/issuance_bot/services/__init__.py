"""Service layer package."""

__all__ = [
    "ChannelEventIngestService",
    "ChannelListenerState",
    "IntentRuleEngine",
    "OcrIngestService",
    "compute_new_messages",
    "compute_window_size",
]


def __getattr__(name: str) -> object:
    if name == "ChannelEventIngestService":
        from issuance_bot.services.channel_event_ingest import ChannelEventIngestService

        return ChannelEventIngestService
    if name == "OcrIngestService":
        from issuance_bot.services.ocr_ingest import OcrIngestService

        return OcrIngestService
    if name == "IntentRuleEngine":
        from issuance_bot.services.intent_rule_engine import IntentRuleEngine

        return IntentRuleEngine
    if name in {"ChannelListenerState", "compute_new_messages", "compute_window_size"}:
        from issuance_bot.services.channel_listener import ChannelListenerState, compute_new_messages, compute_window_size

        return {
            "ChannelListenerState": ChannelListenerState,
            "compute_new_messages": compute_new_messages,
            "compute_window_size": compute_window_size,
        }[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
