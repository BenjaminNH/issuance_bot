from __future__ import annotations

from pathlib import Path

from sqlmodel import Session

from issuance_bot.domain.enums import IntentType, OcrStatus, ProcessingStatus
from issuance_bot.infra.db.models import ChatSession, InboundEvent, MediaAsset, OcrResult
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings
from issuance_bot.services.candidate_window import CandidateWindowBuilder
from issuance_bot.services.intent_llm_evaluator import IntentLlmEvaluator, LlmContractError


class _FakeChatAdapter:
    provider_name = "fake"

    def chat_completion(
        self,
        *,
        messages: list[dict[str, object]],
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        assert "专门的保险出单群" in str(messages[1]["content"])
        return """
        {
          "window_action": "process",
          "intent": "new_issuance_request",
          "intent_confidence": 0.87,
          "trigger_reason": "document_signal",
          "customer_display_name": "刘湘林",
          "consume_strategy": {
            "mode": "all_primary_pending",
            "through_event_id": null,
            "event_ids": []
          },
          "case_binding": {
            "mode": "create_new_case",
            "target_case_id": null,
            "binding_confidence": 0.91,
            "reason": "document signal starts a new case"
          },
          "amount_semantics": {
            "kind": "none",
            "raw_amount": null,
            "raw_text": null,
            "amount_confidence": null,
            "needs_catalog_resolution": false
          },
          "payment_signal": {
            "kind": "none",
            "confidence": 0.0,
            "evidence_text": null
          },
          "party_hints": [],
          "needs_more_context": {
            "required": false,
            "min_additional_messages": 0,
            "reason": null
          },
          "episode_count": 1,
          "episodes": []
        }
        """


class _MissingKeysChatAdapter:
    provider_name = "fake"

    def chat_completion(
        self,
        *,
        messages: list[dict[str, object]],
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        return """
        {
          "window_action": "process",
          "intent": "payment_related",
          "intent_confidence": 0.91,
          "trigger_reason": "broken_payload",
          "customer_display_name": null,
          "consume_strategy": {
            "mode": "all_primary_pending",
            "through_event_id": null
          },
          "case_binding": {
            "mode": "payment_for_existing_case",
            "target_case_id": "case-1",
            "binding_confidence": 0.91
          },
          "amount_semantics": {
            "kind": "none",
            "raw_amount": null,
            "raw_text": null,
            "amount_confidence": null
          },
          "party_hints": [],
          "episode_count": 1,
          "episodes": []
        }
        """


def _build_session(tmp_path: Path) -> Session:
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)
    init_db(engine)
    return Session(engine)


def test_intent_llm_evaluator_parses_candidate_window_response(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-img-1",
                session_id="wechat_desktop:testbot",
                message_type="image",
                fingerprint="fp-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 0},
            )
        )
        session.add(
            MediaAsset(
                id="media-1",
                event_id="evt-img-1",
                session_id="wechat_desktop:testbot",
                file_path="var/channel/downloads/id-card.jpg",
                media_hash="hash-1",
                ocr_status=OcrStatus.COMPLETED,
                doc_type="id_card",
            )
        )
        session.add(
            OcrResult(
                id="ocr-1",
                media_id="media-1",
                provider="tencent_ocr",
                doc_type="id_card",
                fields_json={"Name": "刘湘林"},
            )
        )
        session.commit()

        window = CandidateWindowBuilder(session).build_for_session(
            session_id="wechat_desktop:testbot",
            window_size=20,
        )
        assert window is not None

    evaluation = IntentLlmEvaluator(_FakeChatAdapter()).evaluate(window)

    assert evaluation.intent == IntentType.NEW_ISSUANCE_REQUEST
    assert evaluation.customer_display_name == "刘湘林"


class _StructuredChatAdapter:
    provider_name = "fake"

    def chat_completion(
        self,
        *,
        messages: list[dict[str, object]],
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        user_content = str(messages[1]["content"])
        assert '"recent_processed_context"' in user_content
        assert "意外险也要" in user_content
        assert '"open_case_summaries"' in user_content
        return """
        {
          "window_action": "split_required",
          "intent": "new_issuance_request",
          "intent_confidence": 0.93,
          "trigger_reason": "llm_episode_split",
          "customer_display_name": "张三",
          "episode_count": 2,
          "episodes": [
            {
              "start_index": 0,
              "end_index": 0,
              "intent": "new_issuance_request",
              "confidence": 0.93,
              "case_binding": {
                "mode": "create_new_case",
                "target_case_id": null,
                "binding_confidence": 0.91,
                "reason": "first message starts a fresh issuance request"
              },
              "amount_semantics": {
                "kind": "accident_addon",
                "raw_amount": 300,
                "raw_text": "300",
                "amount_confidence": 0.86,
                "needs_catalog_resolution": false
              },
              "payment_signal": {
                "kind": "none",
                "confidence": 0.05,
                "evidence_text": null
              },
              "party_hints": [
                {
                  "role": "insured_person",
                  "name": "张三",
                  "confidence": 0.8,
                  "source_text": "保险出张三"
                }
              ],
              "customer_display_name": "张三"
            },
            {
              "start_index": 1,
              "end_index": 1,
              "intent": "new_issuance_request",
              "confidence": 0.71,
              "case_binding": {
                "mode": "create_new_case",
                "target_case_id": null,
                "binding_confidence": 0.65,
                "reason": "second message may belong to another episode"
              },
              "amount_semantics": {
                "kind": "none",
                "raw_amount": null,
                "raw_text": null,
                "amount_confidence": null,
                "needs_catalog_resolution": false
              },
              "payment_signal": {
                "kind": "none",
                "confidence": 0.01,
                "evidence_text": null
              },
              "party_hints": []
            }
          ],
          "consume_strategy": {
            "mode": "through_event_id",
            "through_event_id": "evt-pending-1",
            "event_ids": []
          },
          "case_binding": {
            "mode": "create_new_case",
            "target_case_id": null,
            "binding_confidence": 0.91,
            "reason": "process the first episode only"
          },
          "amount_semantics": {
            "kind": "accident_addon",
            "raw_amount": 300,
            "raw_text": "300",
            "amount_confidence": 0.86,
            "needs_catalog_resolution": false
          },
          "payment_signal": {
            "kind": "none",
            "confidence": 0.05,
            "evidence_text": null
          },
          "party_hints": [
            {
              "role": "insured_person",
              "name": "张三",
              "confidence": 0.8,
              "source_text": "保险出张三"
            }
          ],
          "needs_more_context": {
            "required": false,
            "min_additional_messages": 0,
            "reason": null
          }
        }
        """


class _PromptCaptureChatAdapter:
    provider_name = "fake"

    def __init__(self) -> None:
        self.messages: list[dict[str, object]] | None = None

    def chat_completion(
        self,
        *,
        messages: list[dict[str, object]],
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        self.messages = messages
        return """
        {
          "window_action": "process",
          "intent": "payment_related",
          "intent_confidence": 0.9,
          "trigger_reason": "prompt_capture",
          "customer_display_name": null,
          "consume_strategy": {
            "mode": "all_primary_pending",
            "through_event_id": null,
            "event_ids": []
          },
          "case_binding": {
            "mode": "payment_for_existing_case",
            "target_case_id": "case-open-1",
            "binding_confidence": 0.9,
            "reason": "single open case"
          },
          "amount_semantics": {
            "kind": "none",
            "raw_amount": null,
            "raw_text": null,
            "amount_confidence": null,
            "needs_catalog_resolution": false
          },
          "payment_signal": {
            "kind": "payment_screenshot",
            "confidence": 0.98,
            "evidence_text": "微信支付 付款成功 交易单号123456"
          },
          "party_hints": [],
          "needs_more_context": {
            "required": false,
            "min_additional_messages": 0,
            "reason": null
          },
          "episode_count": 1,
          "episodes": []
        }
        """


def test_intent_llm_evaluator_parses_structured_response_with_split_and_semantics(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-processed-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="意外险也要",
                fingerprint="fp-processed-1",
                processed_status=ProcessingStatus.COMPLETED,
                raw_payload={"type": "text", "title": "意外险也要", "window_index": 0},
            )
        )
        session.add(
            InboundEvent(
                id="evt-pending-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="300",
                fingerprint="fp-pending-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "300", "window_index": 1},
            )
        )
        session.add(
            InboundEvent(
                id="evt-pending-2",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="保险出张三",
                fingerprint="fp-pending-2",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "保险出张三", "window_index": 2},
            )
        )
        session.commit()

        window = CandidateWindowBuilder(session).build_for_session(
            session_id="wechat_desktop:testbot",
            window_size=20,
        )
        assert window is not None

    evaluation = IntentLlmEvaluator(_StructuredChatAdapter()).evaluate(window)

    assert evaluation.window_action == "split_required"
    assert evaluation.intent == IntentType.NEW_ISSUANCE_REQUEST
    assert evaluation.intent_confidence == 0.93
    assert evaluation.consume_strategy.mode == "through_event_id"
    assert evaluation.consume_strategy.through_event_id == "evt-pending-1"
    assert evaluation.episode_count == 2
    assert len(evaluation.episodes) == 2
    assert evaluation.episodes[0].end_index == 0
    assert evaluation.amount_semantics.kind == "accident_addon"
    assert evaluation.amount_semantics.raw_amount == 300
    assert evaluation.party_hints[0].name == "张三"


def test_intent_llm_evaluator_prompt_includes_required_defaults_and_few_shots(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-processed-pay",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="二维码发你了，付完告诉我",
                fingerprint="fp-processed-pay",
                processed_status=ProcessingStatus.COMPLETED,
                raw_payload={"type": "text", "title": "二维码发你了，付完告诉我", "window_index": 0},
            )
        )
        session.add(
            InboundEvent(
                id="evt-pending-pay",
                session_id="wechat_desktop:testbot",
                message_type="image",
                fingerprint="fp-pending-pay",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "image", "title": "图片", "window_index": 1},
            )
        )
        session.add(
            MediaAsset(
                id="media-pay",
                event_id="evt-pending-pay",
                session_id="wechat_desktop:testbot",
                file_path="var/channel/downloads/pay.jpg",
                media_hash="hash-pay",
                ocr_status=OcrStatus.COMPLETED,
                doc_type="other",
            )
        )
        session.add(
            OcrResult(
                id="ocr-pay",
                media_id="media-pay",
                provider="tencent_ocr",
                doc_type="other",
                fields_json={"text": "微信支付 付款成功 交易单号123456"},
            )
        )
        session.commit()

        window = CandidateWindowBuilder(session).build_for_session(
            session_id="wechat_desktop:testbot",
            window_size=20,
        )
        assert window is not None

    adapter = _PromptCaptureChatAdapter()
    evaluation = IntentLlmEvaluator(adapter).evaluate(window)

    assert evaluation.intent == IntentType.PAYMENT_RELATED
    assert adapter.messages is not None
    system_prompt = str(adapter.messages[0]["content"])
    user_prompt = str(adapter.messages[1]["content"])
    assert "所有顶层字段都必须出现" in system_prompt
    assert "意外险金额通常是 100 的倍数" in system_prompt
    assert "payment_signal.kind 优先为 payment_screenshot" in system_prompt
    assert '"required_top_level_keys"' in user_prompt
    assert '"few_shots"' in user_prompt
    assert '"amount_addon_followup"' in user_prompt
    assert '"payment_screenshot_after_qr"' in user_prompt


def test_intent_llm_evaluator_raises_contract_error_for_missing_required_keys(tmp_path: Path) -> None:
    with _build_session(tmp_path) as session:
        session.add(ChatSession(id="wechat_desktop:testbot", session_name="testbot"))
        session.add(
            InboundEvent(
                id="evt-text-1",
                session_id="wechat_desktop:testbot",
                message_type="text",
                text_preview="已支付",
                fingerprint="fp-1",
                processed_status=ProcessingStatus.PENDING,
                raw_payload={"type": "text", "title": "已支付", "window_index": 0},
            )
        )
        session.commit()

        window = CandidateWindowBuilder(session).build_for_session(
            session_id="wechat_desktop:testbot",
            window_size=20,
        )
        assert window is not None

    try:
        IntentLlmEvaluator(_MissingKeysChatAdapter()).evaluate(window)
    except LlmContractError as exc:
        assert exc.missing_top_level_keys == ["payment_signal", "needs_more_context"]
        assert exc.missing_nested_keys == {
            "consume_strategy": ["event_ids"],
            "case_binding": ["reason"],
            "amount_semantics": ["needs_catalog_resolution"],
            "payment_signal": ["kind", "confidence", "evidence_text"],
            "needs_more_context": ["required", "min_additional_messages", "reason"],
        }
    else:
        raise AssertionError("expected LlmContractError")
