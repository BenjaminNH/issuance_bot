from __future__ import annotations

from issuance_bot.app.workers.pipeline_worker import PipelineWorker


class _FakeChannelWorker:
    def __init__(self) -> None:
        self.called = False

    def run_once(self) -> dict[str, object]:
        self.called = True
        return {"status": "ingested", "ingest": {"created_events": 1}}


class _FakeOcrWorker:
    def __init__(self) -> None:
        self.calls: list[int] = []

    def run_once(self, *, limit: int) -> dict[str, object]:
        self.calls.append(limit)
        return {"status": "completed", "processed_count": 1}


class _FakeIntentWorker:
    def __init__(self) -> None:
        self.calls: list[tuple[int, int]] = []

    def run_once(self, *, limit_sessions: int, window_size: int) -> dict[str, object]:
        self.calls.append((limit_sessions, window_size))
        return {"status": "completed", "selected_count": 1}


class _FakeMailWorker:
    def __init__(self) -> None:
        self.called = False

    def run_once(self) -> dict[str, object]:
        self.called = True
        return {"status": "completed", "processed_count": 1}


class _FakeUnderwritingWorker:
    def __init__(self) -> None:
        self.calls: list[int] = []

    def run_once(self, *, limit_cases: int) -> dict[str, object]:
        self.calls.append(limit_cases)
        return {"status": "completed", "selected_count": 1, "processed_count": 0}


def test_pipeline_worker_runs_all_steps_in_order() -> None:
    channel_worker = _FakeChannelWorker()
    ocr_worker = _FakeOcrWorker()
    intent_worker = _FakeIntentWorker()
    mail_worker = _FakeMailWorker()
    underwriting_worker = _FakeUnderwritingWorker()
    worker = PipelineWorker(
        channel_worker=channel_worker,
        ocr_worker=ocr_worker,
        intent_worker=intent_worker,
        mail_worker=mail_worker,
        underwriting_worker=underwriting_worker,
    )

    summary = worker.run_once(ocr_limit=5, limit_sessions=7, window_size=15, limit_cases=3)

    assert summary["status"] == "completed"
    assert summary["channel"]["status"] == "ingested"
    assert summary["ocr"]["processed_count"] == 1
    assert summary["intent"]["selected_count"] == 1
    assert summary["mail"]["processed_count"] == 1
    assert summary["underwriting"]["selected_count"] == 1
    assert channel_worker.called is True
    assert ocr_worker.calls == [5]
    assert intent_worker.calls == [(7, 15)]
    assert mail_worker.called is True
    assert underwriting_worker.calls == [3]


def test_pipeline_worker_skips_optional_workers_when_not_configured() -> None:
    channel_worker = _FakeChannelWorker()
    intent_worker = _FakeIntentWorker()
    worker = PipelineWorker(
        channel_worker=channel_worker,
        ocr_worker=None,
        intent_worker=intent_worker,
        mail_worker=None,
        underwriting_worker=None,
    )

    summary = worker.run_once(ocr_limit=5, limit_sessions=7, window_size=15)

    assert summary["ocr"]["status"] == "skipped"
    assert summary["ocr"]["reason"] == "not_configured"
    assert summary["mail"]["status"] == "skipped"
    assert summary["mail"]["reason"] == "not_configured"
    assert summary["underwriting"]["status"] == "skipped"
    assert summary["underwriting"]["reason"] == "not_configured"
    assert intent_worker.calls == [(7, 15)]
