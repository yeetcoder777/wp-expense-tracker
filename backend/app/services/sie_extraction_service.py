"""Superlinked Inference Engine (SIE) extraction client with strict timeouts and deterministic validation."""

import re
from urllib.parse import quote

import httpx

from app.config import settings
from app.schemas.transaction import Transaction
from app.services.date_service import get_today
from app.services.extraction_normalization import (
    ALLOWED_CATEGORIES,
    normalize_amount,
    resolve_date,
    split_transaction_segments,
    validate_and_build_transaction,
)

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}

SIE_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "transaction_type": {"type": "string", "enum": ["expense", "income"]},
        "amount": {"type": "string"},
        "currency": {"type": "string"},
        "purpose": {"type": "string"},
        "person": {"type": "string"},
        "date": {"type": "string"},
        "category": {"type": "string", "enum": list(ALLOWED_CATEGORIES)},
    },
}


class SIEProviderError(RuntimeError):
    """Transient or configuration error from the SIE HTTP API."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _find_date_spans(text: str, raw_date: str | None, today) -> list[tuple[int, int, str]]:
    if not isinstance(raw_date, str) or not raw_date.strip():
        return []
    cleaned = raw_date.strip()
    resolve_date(cleaned, today)
    match = re.search(re.escape(cleaned), text, re.I)
    if match:
        return [(match.start(), match.end(), match.group())]
    return [(0, 0, cleaned)]


def normalize_sie_item(text: str, data: object) -> Transaction:
    """Validate SIE structured output against the source message text."""
    if not isinstance(data, dict):
        raise ValueError("Invalid SIE item payload")
    raw_amount = data.get("amount")
    if not isinstance(raw_amount, str) or not raw_amount.strip():
        raise ValueError("SIE response missing transaction amount")
    amount = normalize_amount(raw_amount)

    kind = data.get("transaction_type")
    if not isinstance(kind, str):
        raise ValueError("SIE response missing transaction_type")
    kind = kind.strip().lower()

    category = data.get("category")
    if not isinstance(category, str) or category.strip().lower() not in ALLOWED_CATEGORIES:
        raise ValueError("SIE response had invalid category")

    today = get_today()
    date_spans = _find_date_spans(text, data.get("date"), today)
    currency_val = data.get("currency")
    currency_tokens = [currency_val] if isinstance(currency_val, str) and currency_val.strip() else []

    return validate_and_build_transaction(
        text,
        amount=amount,
        kind=kind,
        category=category,
        purpose=data.get("purpose"),
        person=data.get("person"),
        date_spans=date_spans,
        currency_tokens=currency_tokens,
        today=today,
    )


def _request_sie(segments: list[str]) -> dict:
    api_key = (settings.sie_api_key or "").strip()
    if not api_key:
        raise SIEProviderError("missing_key", "SIE_API_KEY is not configured")

    url = f"{settings.sie_base_url.rstrip('/')}/v1/extract/{quote(settings.sie_model, safe='')}"
    payload = {
        "items": [{"text": segment} for segment in segments],
        "params": {"output_schema": SIE_OUTPUT_SCHEMA},
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    last_error: Exception | None = None
    with httpx.Client(timeout=settings.sie_timeout_seconds) as client:
        for attempt in range(settings.sie_max_retries + 1):
            try:
                response = client.post(url, json=payload, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt < settings.sie_max_retries:
                    continue
                raise SIEProviderError("provider_error", f"SIE request failed: {type(exc).__name__}") from exc

            if response.status_code in _RETRYABLE_STATUS_CODES and attempt < settings.sie_max_retries:
                continue
            if response.status_code >= 400:
                raise SIEProviderError("provider_error", f"SIE returned HTTP {response.status_code}")

            try:
                return response.json()
            except ValueError as exc:
                raise SIEProviderError("invalid_response", "SIE returned invalid JSON") from exc

    raise SIEProviderError("provider_error", f"SIE request failed: {last_error}")


def extract_sie_transactions(message: str) -> list[Transaction]:
    segments = split_transaction_segments(message)
    body = _request_sie(segments)
    items = body.get("items")
    if not isinstance(items, list) or len(items) != len(segments):
        raise SIEProviderError("invalid_response", "SIE response item count did not match input")
    return [normalize_sie_item(text, item.get("data") if isinstance(item, dict) else None)
            for text, item in zip(segments, items)]
