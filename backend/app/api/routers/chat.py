from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Literal, Protocol
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import actor_for, get_orchestrator, get_session, require_session
from app.contracts.enums import EventType, IncidentReportedVia, RealityBadge
from app.core.auth import Operator
from app.core.journal import append_event
from app.core.orchestrator import Orchestrator
from app.core.tables import people
from app.ingestion.mistral_client import MistralClient
from app.ingestion.ollama_client import OllamaClient, text_engine
from app.intake.reporting import SERIAL_QUESTION, FailureReport, SerialClarification, report_failure

router = APIRouter(prefix="/chat", tags=["chat"])
logger = logging.getLogger(__name__)


def rephrase_with_mistral(text: str) -> str:
    return MistralClient().rephrase(text)


def rephrase_with_ollama(text: str) -> str:
    return OllamaClient().rephrase(text)


DISCLOSURE_TEXT = (
    "Cette conversation est assistée par une intelligence artificielle. "
    "Toute décision de garantie reste soumise à validation humaine."
)


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str
    role: Literal["human", "assistant"]
    text: str | None = None
    text_key: str | None = Field(default=None, alias="textKey")
    text_params: dict[str, str] | None = Field(default=None, alias="textParams")


@dataclass
class ConversationState:
    messages: list[ChatMessage]
    owner_id: str | None = None
    pending_serials: dict[UUID, SerialClarification] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class ChatConversation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    conversation_id: str
    messages: list[ChatMessage]
    disclosure_text: str
    disclosure_key: str | None = "aiDisclosure"


class ChatMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=4000)
    reporter_id: UUID

    @field_validator("text")
    @classmethod
    def non_blank_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Message must not be blank")
        return value


class ChatReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: ChatMessage
    messages: list[ChatMessage]
    case_id: str | None = None
    equipment: str | None = None
    identified_equipment: str | None = None
    questions: list[str] = Field(default_factory=list)
    clarifying_questions: list[str] = Field(default_factory=list)
    ai_fallback: bool = False


class ChatLLM(Protocol):
    async def rephrase_reply(
        self,
        *,
        text: str,
        equipment: str | None,
        questions: list[str],
        case_id: str | None,
    ) -> str: ...


def _report_chat_failure(
    session: Session,
    body: ChatMessageRequest,
    pending_serial: SerialClarification | None,
    badge: RealityBadge,
) -> FailureReport:
    if (
        session.execute(select(people.c.id).where(people.c.id == str(body.reporter_id))).first()
        is None
    ):
        raise HTTPException(status_code=404, detail="Reporter not found")
    result = report_failure(
        session,
        body.reporter_id,
        body.text,
        reported_via=IncidentReportedVia.CHAT,
        badge=badge,
        pending_serial=pending_serial,
    )
    session.commit()
    return result


@router.post("/conversations", response_model=ChatConversation)
def start_conversation(
    request: Request,
    session: Session = Depends(get_session),
    operator: Operator = Depends(require_session),
) -> ChatConversation:
    conversation_id = str(uuid4())
    production = request.app.state.app_settings.is_production
    greeting = "greetingProduction" if production else "greeting"
    messages = [ChatMessage(id=str(uuid4()), role="assistant", text_key=greeting)]
    conversations: dict[str, ConversationState] = request.app.state.chat_conversations
    conversations[conversation_id] = ConversationState(
        messages, owner_id=operator.person_id if production else None
    )
    append_event(
        session,
        EventType.CHAT_DISCLOSURE,
        actor="system",
        payload={
            "conversation_id": conversation_id,
            "disclosure_text": DISCLOSURE_TEXT,
        },
    )
    session.commit()
    return ChatConversation(
        id=conversation_id,
        conversation_id=conversation_id,
        messages=messages,
        disclosure_text=DISCLOSURE_TEXT,
    )


@router.post(
    "/conversations/{conversation_id}/messages",
    response_model=ChatReply,
)
async def send_message(
    conversation_id: str,
    body: ChatMessageRequest,
    request: Request,
    session: Session = Depends(get_session),
    orchestrator: Orchestrator = Depends(get_orchestrator),
    operator: Operator = Depends(require_session),
) -> ChatReply:
    conversations: dict[str, ConversationState] = request.app.state.chat_conversations
    conversation = conversations.get(conversation_id)
    production = request.app.state.app_settings.is_production
    if conversation is None or (production and conversation.owner_id != operator.person_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    if production:
        actor_for(operator, body.reporter_id)
    messages = conversation.messages
    async with conversation.lock:
        result = await asyncio.to_thread(
            _report_chat_failure,
            session,
            body,
            conversation.pending_serials.get(body.reporter_id),
            RealityBadge.REAL if production else RealityBadge.SIMULATED,
        )
        if result.serial_clarification is None:
            conversation.pending_serials.pop(body.reporter_id, None)
        else:
            conversation.pending_serials[body.reporter_id] = result.serial_clarification
        messages.append(ChatMessage(id=str(uuid4()), role="human", text=body.text.strip()))
    case_id = result.case_id
    equipment_label = result.equipment_label
    questions = result.questions
    reply_text_key: str | None = None
    reply_text_params: dict[str, str] | None = None
    if case_id is not None:
        await orchestrator.run(UUID(case_id))
        reply_text = f"J'ai identifié {equipment_label} et créé le dossier de garantie."
        reply_text_key = "identifiedCreated"
        reply_text_params = {"equipment": equipment_label or ""}
    else:
        reply_text = questions[0]
        if result.candidate_labels:
            reply_text_key = "equipmentChoiceQuestion"
            reply_text_params = {"equipment": ", ".join(result.candidate_labels)}
        elif reply_text == "Quel équipement est concerné ?":
            reply_text_key = "equipmentQuestion"
        elif reply_text == SERIAL_QUESTION:
            reply_text_key = "serialQuestion"
    assistant: ChatLLM | None = request.app.state.services.get("chat_llm")
    engine = text_engine()
    if engine == "mistral" and not production and assistant is None:
        engine = "rules"
    ai_fallback = False
    if reply_text_key not in {"serialQuestion", "equipmentChoiceQuestion"} and engine != "rules":
        try:
            if engine == "ollama":
                reply_text = await asyncio.to_thread(rephrase_with_ollama, reply_text)
            elif assistant is None:
                reply_text = await asyncio.to_thread(rephrase_with_mistral, reply_text)
            else:
                reply_text = await assistant.rephrase_reply(
                    text=reply_text,
                    equipment=equipment_label,
                    questions=questions,
                    case_id=case_id,
                )
        except Exception as exc:
            logger.warning("%s chat rephrasing failed: %s", engine, type(exc).__name__)
            ai_fallback = engine == "ollama"
        else:
            reply_text_key = None
            reply_text_params = None
    reply = ChatMessage(
        id=str(uuid4()),
        role="assistant",
        text=reply_text,
        text_key=reply_text_key,
        text_params=reply_text_params,
    )
    messages.append(reply)
    return ChatReply(
        message=reply,
        messages=messages,
        case_id=case_id,
        equipment=equipment_label,
        identified_equipment=equipment_label,
        questions=questions,
        clarifying_questions=questions,
        ai_fallback=ai_fallback,
    )
