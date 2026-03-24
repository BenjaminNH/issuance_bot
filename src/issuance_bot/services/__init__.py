"""Service layer package."""

__all__ = [
    "ChannelEventIngestService",
    "ChannelListenerState",
    "compute_new_messages",
    "compute_window_size",
]


def __getattr__(name: str) -> object:
    if name == "ChannelEventIngestService":
        from issuance_bot.services.channel_event_ingest import ChannelEventIngestService

        return ChannelEventIngestService
    if name in {"ChannelListenerState", "compute_new_messages", "compute_window_size"}:
        from issuance_bot.services.channel_listener import ChannelListenerState, compute_new_messages, compute_window_size

        return {
            "ChannelListenerState": ChannelListenerState,
            "compute_new_messages": compute_new_messages,
            "compute_window_size": compute_window_size,
        }[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
