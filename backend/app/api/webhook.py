import logging
import re
from collections.abc import Sequence

from fastapi import APIRouter, Form, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from twilio.request_validator import RequestValidator
from twilio.twiml.messaging_response import MessagingResponse

from app.config import settings
from app.db.database import SessionLocal
from app.db.models import ProcessedWebhook, TransactionDB
from app.schemas.transaction import Transaction
from app.services.llm_service import detect_intent, extract_transactions, extract_category_query, extract_category_list_query
from app.services.transaction_service import save_transaction
from app.services.conversation_service import get_missing_fields, get_pending, save_pending, clear_pending
from app.services.transaction_command_service import handle_transaction_command
from app.services.budget_command_service import handle_budget_command
from app.services.budget_service import evaluate_budget_alerts
from app.services.whatsapp_query_service import query_reply
from app.services.transaction_extraction_service import ExtractionUnavailable
from app.services.dashboard_auth_service import approve_login

router = APIRouter()
logger = logging.getLogger("uvicorn.error")

_QUERY_OR_COMMAND_RE = re.compile(
    r"(?:\?|"
    r"^(?:how\s+(?:much|many)|what(?:'s|s|\s+is|\s+did|\s+have|\s+was|\s*$)|"
    r"tell\s+me|show\s+(?:me\s+|my\s+|all\s+|the\s+)?(?:transactions?|expenses?|spending|income|summary|budgets?|total|recent)|"
    r"list\s+(?:my\s+|all\s+)?(?:transactions?|expenses?|spending|income|budgets?)|"
    r"give\s+(?:me\s+)?(?:my\s+|a\s+)?(?:summary|report|total|expenses?)|"
    r"check\s+(?:my\s+|the\s+)?(?:spending|expenses?|income|budgets?|transactions?|balance|summary)|"
    r"monthly\s+summary|recent\s+(?:transactions?|expenses?|entries)|"
    r"undo|delete|remove|edit|change|update|cancel|help|hi|hello|hey|menu|commands?)\b|"
    r"\b(?:did\s+i\s+(?:spend|earn)|have\s+i\s+(?:spent|earned)|total\s+(?:spending|spent|expenses?|income|earned)|"
    r"(?:today|yesterday|this\s+week|this\s+month|last\s+month)(?:'s)?\s+(?:spending|spent|expenses?|income|transactions?))\b|"
    r"(?:[₹$€£]|\b(?:spent|paid|received|earned)\b.*\d))",
    re.I,
)


def _looks_like_query_or_command(text: str) -> bool:
    return bool(_QUERY_OR_COMMAND_RE.search(text.strip()))


def _pending_reminder(pending: Transaction) -> str:
    return (
        f"\n\nPending {pending.currency} {pending.amount:.2f} is still waiting for its purpose. "
        "Reply with what it was for, or send 'cancel'."
    )


async def _resolve_query_reply(db: Session, user_id: str, body: str, intent: str) -> str | None:
    category = None
    if intent == "category_query":
        category = await run_in_threadpool(extract_category_query, body)
    elif intent == "category_list_query":
        category = await run_in_threadpool(extract_category_list_query, body)
    return query_reply(db, user_id, intent, category)


def xml_reply(message: str) -> Response:
    response = MessagingResponse()
    response.message(message)
    return Response(content=str(response), media_type="application/xml")


def validate_twilio_request(request: Request, form_data) -> bool:
    if not settings.twilio_auth_token:
        if settings.environment.lower() == "production":
            raise HTTPException(status_code=503, detail="Twilio signature validation is not configured")
        return False
    validator = RequestValidator(settings.twilio_auth_token)
    callback = settings.twilio_webhook_url or str(request.url)
    if not validator.validate(callback, form_data, request.headers.get("X-Twilio-Signature", "")):
        raise HTTPException(status_code=403, detail="Invalid Twilio request signature")
    return True


def already_processed(db: Session, message_sid: str | None) -> bool:
    return bool(message_sid and db.get(ProcessedWebhook, message_sid))


def commit_with_webhook_claim(db: Session, user_id: str, message_sid: str | None) -> bool:
    """Commit pending DB work together with the ProcessedWebhook claim atomically."""
    if message_sid:
        db.add(ProcessedWebhook(message_sid=message_sid, user_id=user_id))
    try:
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        if already_processed(db, message_sid):
            return False
        raise


def claim_processed_webhook(db: Session, user_id: str, message_sid: str | None) -> bool:
    if not message_sid:
        return True
    return commit_with_webhook_claim(db, user_id, message_sid)


def save_webhook_transactions(
    db: Session, user_id: str, transactions: Sequence[Transaction], message_sid: str | None,
) -> tuple[list[TransactionDB], bool]:
    if already_processed(db, message_sid):
        return [], True
    saved = [save_transaction(db, user_id, item, commit=False) for item in transactions]
    if not commit_with_webhook_claim(db, user_id, message_sid):
        return [], True
    for item in saved:
        db.refresh(item)
    return saved, False


def record_reply(db, user_id, transactions, message_sid):
    saved, duplicate = save_webhook_transactions(db, user_id, transactions, message_sid)
    if duplicate:
        return "That transaction was already recorded."
    lines = ["Recorded transactions:"] if len(saved) > 1 else []
    for item in saved:
        action = "received" if item.transaction_type == "income" else "spent"
        detail = f" for {item.purpose}" if item.purpose else ""
        lines.append(f"Recorded {item.currency} {item.amount:.2f} {action}{detail}. #{item.id}")
    for item in saved:
        lines.extend(evaluate_budget_alerts(db, user_id, item))
    logger.info("Saved %s transaction(s) for webhook %s", len(saved), message_sid)
    return "\n".join(lines)


@router.post("/whatsapp")
async def whatsapp_webhook(
    request: Request,
    Body: str = Form(...),
    From: str = Form(...),
    MessageSid: str | None = Form(default=None),
    MediaUrl0: str | None = Form(default=None),
    MediaContentType0: str | None = Form(default=None),
):
    verified_twilio = validate_twilio_request(request, await request.form())
    db = SessionLocal()
    try:
        if already_processed(db, MessageSid):
            return xml_reply("That message was already processed.")
        # Sign-in must precede pending transaction answers and AI classification.
        login = re.fullmatch(r"login\s+([A-Fa-f0-9]{16})", Body.strip(), re.I)
        if login:
            reply = approve_login(db, From, login.group(1), verified_twilio=verified_twilio)
            claim_processed_webhook(db, From, MessageSid)
            return xml_reply(reply)
        if re.match(r"^login(?:\s|$)", Body.strip(), re.I):
            return xml_reply("Open your dashboard to get a new sign-in code, then send the exact login command shown there.")
        if MediaUrl0:
            return xml_reply("To review and import receipt images or bank CSV files, open the tracker dashboard and choose Imports.")

        changes_state = bool(re.match(
            r"^(?:undo(?:\s+last(?:\s+transaction)?)?|"
            r"(?:delete|remove)\s+(?:transaction\s+)?(?:#?\d+|last)|"
            r"(?:edit|change|update)\s+(?:transaction\s+)?(?:#?\d+|last)\s+"
            r"(?:amount|date|category|purpose)\b|"
            r"(?:set|create|update)\s+.+\bbudget\b)", Body.strip().lower(),
        ))
        for handler in (handle_transaction_command, handle_budget_command):
            reply = handler(db, From, Body, commit=not changes_state)
            if reply is not None:
                if changes_state and not commit_with_webhook_claim(db, From, MessageSid):
                    return xml_reply("That message was already processed.")
                still_pending = get_pending(db, From)
                if still_pending:
                    reply += _pending_reminder(still_pending[0])
                return xml_reply(reply)

        pending_data = get_pending(db, From)
        if pending_data:
            pending, field = pending_data
            stripped = Body.strip()
            if not stripped:
                return xml_reply("What was the purpose? Reply with a short description, or send 'cancel'.")
            if _looks_like_query_or_command(stripped):
                intent = await run_in_threadpool(detect_intent, stripped)
                logger.info("Pending follow-up detected intent: %s", intent)
                reply = await _resolve_query_reply(db, From, stripped, intent)
                if reply is not None:
                    return xml_reply(reply + _pending_reminder(pending))
                if intent != "transaction" or re.search(r"\d", stripped):
                    return xml_reply(
                        f"I still have a pending {pending.transaction_type} of "
                        f"{pending.currency} {pending.amount:.2f}. "
                        "Reply with what it was for, or send 'cancel'."
                    )
            pending = Transaction.model_validate({**pending.model_dump(), field: stripped})
            missing = get_missing_fields(pending)
            if missing:
                save_pending(db, From, pending, missing[0])
                return xml_reply("What was the purpose?")
            reply = record_reply(db, From, [pending], MessageSid)
            clear_pending(db, From)
            return xml_reply(reply)

        intent = await run_in_threadpool(detect_intent, Body)
        logger.info("Detected intent: %s", intent)
        reply = await _resolve_query_reply(db, From, Body, intent)
        if reply is not None:
            return xml_reply(reply)
        if intent != "transaction":
            return xml_reply("I can record expenses and show your spending. Try 'Paid ₹500 for lunch', 'show my budgets', or 'undo last'.")

        transactions = await run_in_threadpool(extract_transactions, Body)
        logger.info("LLM transactions: %s", len(transactions))
        missing = [get_missing_fields(item) for item in transactions]
        if len(transactions) > 1 and any(missing):
            if not claim_processed_webhook(db, From, MessageSid):
                return xml_reply("That message was already processed.")
            return xml_reply("I found multiple transactions, but need more details for at least one. Please send each transaction in a separate message so I can ask follow-up questions.")
        if missing[0]:
            save_pending(db, From, transactions[0], missing[0][0])
            if not claim_processed_webhook(db, From, MessageSid):
                return xml_reply("That message was already processed.")
            question = "What was this income for?" if transactions[0].transaction_type == "income" else "What was the purpose?"
            return xml_reply(question)
        return xml_reply(record_reply(db, From, transactions, MessageSid))
    except ExtractionUnavailable as exc:
        db.rollback()
        return xml_reply(str(exc))
    except Exception:
        db.rollback()
        logger.exception("Could not process webhook %s", MessageSid)
        return xml_reply("Sorry, I couldn't process that transaction. Please try again.")
    finally:
        db.close()
