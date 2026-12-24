"""Select Groq, SIE Serverless, or local GLiNER2 extraction behind one transaction API."""

import logging
from time import perf_counter

from app.config import settings
from app.schemas.transaction import Transaction

logger = logging.getLogger("uvicorn.error")


class ExtractionUnavailable(ValueError):
    """Input needs clarification or the selected extractor is unavailable."""


def _run_with_fallback(provider: str, extractor, message: str, *, allow_groq_fallback: bool, groq_fn) -> list[Transaction]:
    started = perf_counter()
    try:
        result = extractor(message)
    except (ImportError, OSError, ValueError, RuntimeError) as exc:
        reason = getattr(exc, "reason", None) or type(exc).__name__
        if allow_groq_fallback:
            logger.warning("Extraction fallback: provider=%s target=groq reason=%s", provider, reason)
            return groq_fn(message)
        logger.warning("Extraction declined: provider=%s reason=%s", provider, reason)
        raise ExtractionUnavailable(
            "I couldn't reliably extract that entry. Please send one transaction "
            "per line with an amount and purpose, for example 'Spent ₹250 on coffee today'."
        ) from exc
    logger.info("Transaction extraction: provider=%s count=%d elapsed_ms=%.1f", provider, len(result), (perf_counter() - started) * 1000)
    return result


def extract_transactions(message: str) -> list[Transaction]:
    from app.services.llm_service import extract_transactions_groq

    if settings.extraction_provider == "groq":
        return extract_transactions_groq(message)
    if settings.extraction_provider == "sie":
        from app.services.sie_extraction_service import extract_sie_transactions

        return _run_with_fallback(
            "sie",
            extract_sie_transactions,
            message,
            allow_groq_fallback=settings.sie_fallback_to_groq,
            groq_fn=extract_transactions_groq,
        )

    from app.services.local_extraction_service import extract_local_transactions

    return _run_with_fallback(
        "gliner2",
        extract_local_transactions,
        message,
        allow_groq_fallback=settings.gliner2_fallback_to_groq,
        groq_fn=extract_transactions_groq,
    )
