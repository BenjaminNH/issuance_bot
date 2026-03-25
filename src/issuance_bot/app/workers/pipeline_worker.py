from __future__ import annotations

from dataclasses import dataclass
from typing import Any


def worker_summary() -> dict[str, object]:
    return {
        "worker": "pipeline_worker",
        "status": "configured",
        "capabilities": {
            "name": "pipeline.worker",
            "configured": True,
            "details": "Single-process pipeline can run channel sync, OCR, and intent evaluation in order.",
        },
    }


@dataclass(slots=True)
class PipelineWorker:
    channel_worker: Any
    intent_worker: Any
    ocr_worker: Any | None = None
    mail_worker: Any | None = None
    underwriting_worker: Any | None = None

    def run_once(
        self,
        *,
        ocr_limit: int,
        limit_sessions: int,
        window_size: int,
        limit_cases: int = 5,
    ) -> dict[str, object]:
        channel_result = self.channel_worker.run_once()
        if self.ocr_worker is None:
            ocr_result: dict[str, object] = {
                "worker": "ocr_worker",
                "status": "skipped",
                "reason": "not_configured",
            }
        else:
            ocr_result = self.ocr_worker.run_once(limit=ocr_limit)
        intent_result = self.intent_worker.run_once(
            limit_sessions=limit_sessions,
            window_size=window_size,
        )
        if self.mail_worker is None:
            mail_result: dict[str, object] = {
                "worker": "mail_ingest_worker",
                "status": "skipped",
                "reason": "not_configured",
            }
        else:
            mail_result = self.mail_worker.run_once()
        if self.underwriting_worker is None:
            underwriting_result: dict[str, object] = {
                "worker": "underwriting_worker",
                "status": "skipped",
                "reason": "not_configured",
            }
        else:
            underwriting_result = self.underwriting_worker.run_once(limit_cases=limit_cases)
        return {
            "worker": "pipeline_worker",
            "status": "completed",
            "channel": channel_result,
            "ocr": ocr_result,
            "intent": intent_result,
            "mail": mail_result,
            "underwriting": underwriting_result,
        }
