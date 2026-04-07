"""Worker entry points."""

__all__ = [
    "ChannelIngestWorker",
    "ChannelMultiIngestWorker",
    "ChannelWorker",
    "ChannelWorkerOutcome",
    "IntentWorker",
    "MailIngestWorker",
    "OcrWorker",
    "OrchestratorWorker",
    "PipelineWorker",
    "UnderwritingWorker",
    "WeChatOutboundWorker",
    "channel_worker_summary",
    "intent_worker_summary",
    "mail_ingest_worker_summary",
    "mail_worker_summary",
    "ocr_worker_summary",
    "orchestrator_worker_summary",
    "pipeline_worker_summary",
    "underwriting_worker_summary",
    "wechat_outbound_worker_summary",
]


def __getattr__(name: str) -> object:
    if name == "ChannelIngestWorker":
        from issuance_bot.app.workers.channel_ingest_worker import ChannelIngestWorker

        return ChannelIngestWorker
    if name == "OcrWorker":
        from issuance_bot.app.workers.ocr_worker import OcrWorker

        return OcrWorker
    if name == "ChannelMultiIngestWorker":
        from issuance_bot.app.workers.channel_multi_ingest_worker import ChannelMultiIngestWorker

        return ChannelMultiIngestWorker
    if name == "IntentWorker":
        from issuance_bot.app.workers.intent_worker import IntentWorker

        return IntentWorker
    if name == "OrchestratorWorker":
        from issuance_bot.app.workers.orchestrator_worker import OrchestratorWorker

        return OrchestratorWorker
    if name == "MailIngestWorker":
        from issuance_bot.app.workers.mail_ingest_worker import MailIngestWorker

        return MailIngestWorker
    if name == "PipelineWorker":
        from issuance_bot.app.workers.pipeline_worker import PipelineWorker

        return PipelineWorker
    if name == "UnderwritingWorker":
        from issuance_bot.app.workers.underwriting_worker import UnderwritingWorker

        return UnderwritingWorker
    if name == "WeChatOutboundWorker":
        from issuance_bot.app.workers.wechat_outbound_worker import WeChatOutboundWorker

        return WeChatOutboundWorker
    if name in {"ChannelWorker", "ChannelWorkerOutcome", "channel_worker_summary"}:
        from issuance_bot.app.workers.channel_worker import ChannelWorker, ChannelWorkerOutcome, worker_summary

        return {
            "ChannelWorker": ChannelWorker,
            "ChannelWorkerOutcome": ChannelWorkerOutcome,
            "channel_worker_summary": worker_summary,
        }[name]
    if name == "ocr_worker_summary":
        from issuance_bot.app.workers.ocr_worker import worker_summary

        return worker_summary
    if name == "mail_worker_summary":
        from issuance_bot.app.workers.mail_worker import worker_summary

        return worker_summary
    if name == "mail_ingest_worker_summary":
        from issuance_bot.app.workers.mail_ingest_worker import worker_summary

        return worker_summary
    if name == "intent_worker_summary":
        from issuance_bot.app.workers.intent_worker import worker_summary

        return worker_summary
    if name == "pipeline_worker_summary":
        from issuance_bot.app.workers.pipeline_worker import worker_summary

        return worker_summary
    if name == "underwriting_worker_summary":
        from issuance_bot.app.workers.underwriting_worker import worker_summary

        return worker_summary
    if name == "orchestrator_worker_summary":
        from issuance_bot.app.workers.orchestrator_worker import worker_summary

        return worker_summary
    if name == "wechat_outbound_worker_summary":
        from issuance_bot.app.workers.wechat_outbound_worker import worker_summary

        return worker_summary
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
