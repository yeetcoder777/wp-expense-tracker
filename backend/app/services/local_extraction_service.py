"""CPU GLiNER2 extraction with source-span checks and deterministic normalization."""

import logging
import math
from threading import Lock

from app.config import settings
from app.schemas.transaction import Transaction
from app.services.date_service import get_today
from app.services.extraction_normalization import (
    CATEGORY_DESCRIPTIONS,
    normalize_amount as _normalize_amount,
    split_transaction_segments,
    validate_and_build_transaction,
)

logger = logging.getLogger("uvicorn.error")
_load_lock = Lock()
_inference_lock = Lock()
_model = None
_model_key = None


def load_local_model():
    """Load one reusable model; optional ML dependencies stay out of Groq-only startup."""
    global _model, _model_key
    key = (settings.gliner2_model_id, settings.gliner2_revision, settings.gliner2_num_threads)
    with _load_lock:
        if _model is None or _model_key != key:
            import torch
            from gliner2 import AutoExtractor
            from huggingface_hub import snapshot_download

            torch.set_num_threads(settings.gliner2_num_threads)
            directory = snapshot_download(
                repo_id=settings.gliner2_model_id,
                revision=settings.gliner2_revision,
                local_files_only=settings.gliner2_local_files_only,
                allow_patterns=["*.json", "encoder_config/*.json", "*.model", "*.safetensors"],
            )
            model = AutoExtractor.from_pretrained(directory, map_location="cpu")
            model.eval()
            _model, _model_key = model, key
            logger.info("Local extractor ready: provider=gliner2 model=%s device=cpu", settings.gliner2_model_id)
        return _model


def _schema(model):
    return (model.create_schema().entities({
        "amount": "The monetary amount spent or received, including currency if present.",
        "purpose": "What the payment was for, such as coffee, groceries, salary, rent, or bus fare.",
        "person": "The person or merchant paid or who sent money.",
        "date": "When the transaction occurred, including today, yesterday, or a calendar date.",
        "currency": "The currency code, name, or symbol.",
    }).classification("transaction_type", {
        "expense": "Money spent, paid, bought, or given to someone.",
        "income": "Money received or earned, such as salary or payment received.",
    }).classification("category", CATEGORY_DESCRIPTIONS))


def _entities(text, result, name):
    entities = result.get("entities", {})
    if not isinstance(entities, dict):
        raise ValueError("Invalid entity response")
    values = entities.get(name, [])
    if not isinstance(values, list):
        raise ValueError("Invalid entity response")
    accepted = []
    for entity in values:
        if not isinstance(entity, dict):
            raise ValueError("Invalid entity response")
        value = entity.get("text")
        confidence = float(entity.get("confidence", 0))
        if not isinstance(value, str) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
            raise ValueError("Invalid entity response")
        if confidence < settings.gliner2_entity_threshold:
            continue
        start, end = entity.get("start"), entity.get("end")
        if (type(start) is not int or type(end) is not int
                or not 0 <= start < end <= len(text) or text[start:end] != value):
            raise ValueError("Extracted text does not match its source span")
        accepted.append(entity)
    return sorted(accepted, key=lambda item: item["confidence"], reverse=True)


def _classification(result, name, choices):
    value = result.get(name, {})
    if not isinstance(value, dict):
        raise ValueError("Invalid classification response")
    label, confidence = value.get("label"), float(value.get("confidence", 0))
    if label not in choices or not math.isfinite(confidence) or not 0 <= confidence <= 1:
        raise ValueError("Invalid classification response")
    return label, confidence


def normalize_local_result(text: str, result: dict) -> Transaction:
    """Do not silently guess among multiple amounts, currencies, or dates."""
    if not isinstance(result, dict):
        raise ValueError("Invalid extraction response")
    amounts = _entities(text, result, "amount")
    dates = _entities(text, result, "date")
    purpose = _entities(text, result, "purpose")
    person = _entities(text, result, "person")
    currencies = _entities(text, result, "currency")

    normalized_amounts = {_normalize_amount(item["text"]) for item in amounts}
    if len(normalized_amounts) != 1:
        raise ValueError("Expected one monetary amount per line")
    amount = normalized_amounts.pop()

    kind, kind_confidence = _classification(result, "transaction_type", {"expense", "income"})
    if kind_confidence < settings.gliner2_classification_threshold:
        raise ValueError("Uncertain income versus expense")
    category, category_confidence = _classification(result, "category", CATEGORY_DESCRIPTIONS)
    if category_confidence < settings.gliner2_classification_threshold:
        category = "other"

    return validate_and_build_transaction(
        text,
        amount=amount,
        kind=kind,
        category=category,
        purpose=purpose[0]["text"] if purpose else None,
        person=person[0]["text"] if person else None,
        date_spans=[(item["start"], item["end"], item["text"]) for item in dates],
        currency_tokens=[item["text"] for item in currencies],
        today=get_today(),
    )


def extract_local_transactions(message: str) -> list[Transaction]:
    import torch

    segments = split_transaction_segments(message)
    model = load_local_model()
    with _inference_lock, torch.inference_mode():
        schema = _schema(model)
        transactions = []
        for text in segments:
            result = model.extract(text, schema, threshold=settings.gliner2_entity_threshold,
                                   include_confidence=True, include_spans=True)
            transactions.append(normalize_local_result(text, result))
        return transactions
