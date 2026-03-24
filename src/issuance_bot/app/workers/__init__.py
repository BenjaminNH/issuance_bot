"""Worker entry points."""

__all__ = [
    "ChannelIngestWorker",
    "ChannelWorker",
    "ChannelWorkerOutcome",
    "channel_worker_summary",
    "mail_worker_summary",
]


def __getattr__(name: str) -> object:
    if name == "ChannelIngestWorker":
        from issuance_bot.app.workers.channel_ingest_worker import ChannelIngestWorker

        return ChannelIngestWorker
    if name in {"ChannelWorker", "ChannelWorkerOutcome", "channel_worker_summary"}:
        from issuance_bot.app.workers.channel_worker import ChannelWorker, ChannelWorkerOutcome, worker_summary

        return {
            "ChannelWorker": ChannelWorker,
            "ChannelWorkerOutcome": ChannelWorkerOutcome,
            "channel_worker_summary": worker_summary,
        }[name]
    if name == "mail_worker_summary":
        from issuance_bot.app.workers.mail_worker import worker_summary

        return worker_summary
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
