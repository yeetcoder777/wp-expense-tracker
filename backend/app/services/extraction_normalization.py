"""Shared deterministic normalization and sanity checks for structured transaction extraction."""

from collections.abc import Sequence
from datetime import date, datetime, time
from decimal import Decimal
import re

from app.schemas.transaction import Transaction
from app.services.date_service import IST

CATEGORY_DESCRIPTIONS = {
    "food": "Coffee, meals, groceries, restaurants.",
    "transport": "Bus, train, taxi, Uber, fuel.",
    "shopping": "Purchases of clothes or electronics.",
    "bills": "Rent, electricity, internet, phone or subscriptions.",
    "entertainment": "Movies, games, leisure.",
    "health": "Doctors or medicines.",
    "education": "School, courses, books.",
    "salary": "Employment salary or wages received.",
    "freelance": "Consulting or freelance income.",
    "other": "Any transaction not described above.",
}

ALLOWED_CATEGORIES = tuple(CATEGORY_DESCRIPTIONS.keys())
ALLOWED_CURRENCIES = {"INR", "USD", "EUR", "GBP"}
CURRENCY_CODE_MAP = {
    "₹": "INR", "$": "USD", "€": "EUR", "£": "GBP",
    "rs": "INR", "rupee": "INR", "rupees": "INR",
    "dollar": "USD", "dollars": "USD",
    "euro": "EUR", "euros": "EUR",
    "pound": "GBP", "pounds": "GBP",
}

_DATE_WORD_RE = re.compile(
    r"\b(?:today|yesterday|tomorrow|\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{4})\b",
    re.I,
)
_GENERIC_PURPOSE_RE = re.compile(r"(?:spent|paid|received|earned|payment|money)", re.I)
_SELF_PRONOUNS = {"i", "me", "my", "myself", "we", "us", "our", "you"}


def split_transaction_segments(message: str) -> list[str]:
    segments = [item.strip() for item in re.split(r"[\r\n;]+", message) if item.strip()]
    if not segments or len(segments) > 20 or any(len(item) > 500 for item in segments):
        raise ValueError("Use up to 20 short transaction lines")
    return segments


def normalize_amount(value: str) -> Decimal:
    value = re.sub(r"(?i)\brs\.(?=\s|\d|$)", "", value)
    normalized = re.sub(r"(?i)\b(?:INR|USD|EUR|GBP|rupees?|dollars?|euros?|pounds?|rs\.?)\b", "", value)
    normalized = re.sub(r"[₹$€£,\s]", "", normalized)
    if not re.fullmatch(r"\+?\d+(?:\.\d{1,2})?", normalized):
        raise ValueError("Amount must be an explicit positive decimal")
    amount = Decimal(normalized)
    if amount <= 0:
        raise ValueError("Amount must be positive")
    return amount


def resolve_date(value: str, today: date) -> date:
    import dateparser

    parsed = dateparser.parse(
        value,
        languages=["en"],
        settings={
            "RELATIVE_BASE": datetime.combine(today, time(12), tzinfo=IST),
            "PREFER_DATES_FROM": "past",
            "DATE_ORDER": "DMY",
            "STRICT_PARSING": True,
        },
    )
    if parsed is None:
        raise ValueError("Could not resolve transaction date")
    return parsed.date()


def clean_purpose(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or _GENERIC_PURPOSE_RE.fullmatch(cleaned):
        return None
    return cleaned


def clean_person(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or cleaned.lower() in _SELF_PRONOUNS:
        return None
    return cleaned


def normalize_category(kind: str, category: str | None) -> str:
    value = category.strip().lower() if isinstance(category, str) else "other"
    if value not in CATEGORY_DESCRIPTIONS:
        value = "other"
    if (kind == "income" and value not in {"salary", "freelance", "other"}) or (
        kind == "expense" and value in {"salary", "freelance"}
    ):
        return "other"
    return value


def validate_and_build_transaction(
    text: str,
    *,
    amount: Decimal,
    kind: str,
    category: str,
    purpose: str | None,
    person: str | None,
    date_spans: Sequence[tuple[int, int, str]],
    currency_tokens: Sequence[str],
    today: date,
) -> Transaction:
    """Verify amount, currency, and date against the raw message text before building a Transaction."""
    if kind not in {"expense", "income"}:
        raise ValueError("Uncertain income versus expense")

    spans = list(date_spans)
    for match in _DATE_WORD_RE.finditer(text):
        if not any(start <= match.start() and end >= match.end() for start, end, _ in spans):
            spans.append((match.start(), match.end(), match.group()))

    masked = list(text)
    day_values = set()
    for start, end, raw_date in spans:
        day_values.add(resolve_date(raw_date, today))
        masked[start:end] = " " * (end - start)

    number_text = "".join(masked)
    numbers = list(re.finditer(r"(?<![\w.])\d[\d,]*(?:\.\d+)?(?![\w.])", number_text))
    if len(numbers) != 1:
        raise ValueError("Ambiguous numeric values; use one clear transaction per line")
    if normalize_amount(numbers[0].group()) != amount:
        raise ValueError("Extracted amount does not match the message")
    if re.search(r"(?:[-−]\s*\d|\d\s*(?:k|lakh|lakhs|crore|crores|thousand|million)\b)", number_text, re.I):
        raise ValueError("Negative and abbreviated amounts need explicit positive values")

    currency_codes = set()
    for code in re.findall(r"\b([A-Z]{3})\s*(?=\d)|(?<=\d)\s*([A-Z]{3})\b", text):
        explicit_code = next(part for part in code if part)
        if explicit_code not in ALLOWED_CURRENCIES:
            raise ValueError("Unsupported explicit currency")
    for token in re.findall(r"[₹$€£]|\b(?:INR|USD|EUR|GBP|rs|rupees?|dollars?|euros?|pounds?)\b", text, re.I):
        currency_codes.add(CURRENCY_CODE_MAP.get(token.lower(), token.upper()))
    for token in currency_tokens:
        cleaned = token.strip().lower().rstrip(".")
        if not cleaned:
            continue
        if cleaned in CURRENCY_CODE_MAP or cleaned.upper() in ALLOWED_CURRENCIES:
            currency_codes.add(CURRENCY_CODE_MAP.get(cleaned, cleaned.upper()))
        else:
            raise ValueError("Unsupported explicit currency")
    if len(currency_codes) > 1:
        raise ValueError("Multiple currencies in one line")
    if len(day_values) > 1:
        raise ValueError("Multiple dates in one transaction")

    return Transaction(
        transaction_type=kind,
        amount=amount,
        currency=next(iter(currency_codes), "INR"),
        purpose=clean_purpose(purpose),
        person=clean_person(person),
        category=normalize_category(kind, category),
        transaction_date=next(iter(day_values), today),
    )
