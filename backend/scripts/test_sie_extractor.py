"""Offline regression tests for the SIE Serverless extraction provider."""

from datetime import date
from decimal import Decimal
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import settings
from app.services import sie_extraction_service as sie
from app.services import transaction_extraction_service as facade


def _mock_response(status_code: int, payload: dict | None = None) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = payload if payload is not None else {}
    return response


class SIEExtractorTests(unittest.TestCase):
    def setUp(self):
        clock = patch.object(sie, "get_today", return_value=date(2026, 12, 24))
        clock.start()
        self.addCleanup(clock.stop)

    def test_valid_single_and_batch_extraction(self):
        payload = {
            "items": [
                {"data": {"transaction_type": "expense", "amount": "250", "currency": "INR",
                          "purpose": "coffee", "date": "yesterday", "category": "food"}},
                {"data": {"transaction_type": "income", "amount": "65000", "currency": "INR",
                          "purpose": "salary", "date": "today", "category": "salary"}},
            ]
        }
        client_cm = MagicMock()
        client_cm.__enter__.return_value.post.return_value = _mock_response(200, payload)

        with patch.object(settings, "extraction_provider", "sie"), \
                patch.object(settings, "sie_api_key", "sk-sie-test"), \
                patch.object(httpx, "Client", return_value=client_cm):
            rows = facade.extract_transactions("Spent 250 INR on coffee yesterday\nReceived 65000 INR salary")

        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[0].amount, rows[0].category, rows[0].transaction_date),
                         (Decimal("250"), "food", date(2026, 12, 23)))
        self.assertEqual((rows[1].transaction_type, rows[1].amount, rows[1].category),
                         ("income", Decimal("65000"), "salary"))
        client_cm.__enter__.return_value.post.assert_called_once()

    def test_missing_purpose_preserves_followup(self):
        payload = {"items": [{"data": {"transaction_type": "expense", "amount": "100",
                                       "currency": "INR", "purpose": "", "category": "other"}}]}
        client_cm = MagicMock()
        client_cm.__enter__.return_value.post.return_value = _mock_response(200, payload)

        with patch.object(settings, "sie_api_key", "sk-sie-test"), \
                patch.object(httpx, "Client", return_value=client_cm):
            rows = sie.extract_sie_transactions("Paid ₹100")

        self.assertEqual(rows[0].amount, Decimal("100"))
        self.assertIsNone(rows[0].purpose)

    def test_timeout_retries_once_then_recovers(self):
        payload = {"items": [{"data": {"transaction_type": "expense", "amount": "250",
                                       "currency": "INR", "purpose": "coffee", "category": "food"}}]}
        client_cm = MagicMock()
        client_cm.__enter__.return_value.post.side_effect = [
            httpx.ReadTimeout("timed out"),
            _mock_response(200, payload),
        ]

        with patch.object(settings, "sie_api_key", "sk-sie-test"), \
                patch.object(settings, "sie_max_retries", 1), \
                patch.object(httpx, "Client", return_value=client_cm):
            rows = sie.extract_sie_transactions("Spent 250 on coffee")

        self.assertEqual(rows[0].amount, Decimal("250"))
        self.assertEqual(client_cm.__enter__.return_value.post.call_count, 2)

    def test_timeout_exhausted_falls_back_to_groq(self):
        client_cm = MagicMock()
        client_cm.__enter__.return_value.post.side_effect = httpx.ReadTimeout("timed out")

        with patch.object(settings, "extraction_provider", "sie"), \
                patch.object(settings, "sie_api_key", "sk-sie-test"), \
                patch.object(settings, "sie_max_retries", 1), \
                patch.object(settings, "sie_fallback_to_groq", True), \
                patch.object(httpx, "Client", return_value=client_cm), \
                patch("app.services.llm_service.extract_transactions_groq", return_value=[]) as groq:
            self.assertEqual(facade.extract_transactions("Spent 250 on coffee"), [])
            groq.assert_called_once_with("Spent 250 on coffee")
        self.assertEqual(client_cm.__enter__.return_value.post.call_count, 2)

    def test_client_error_401_fails_fast_without_retry(self):
        client_cm = MagicMock()
        client_cm.__enter__.return_value.post.return_value = _mock_response(401)

        with patch.object(settings, "extraction_provider", "sie"), \
                patch.object(settings, "sie_api_key", "bad-key"), \
                patch.object(settings, "sie_max_retries", 1), \
                patch.object(settings, "sie_fallback_to_groq", True), \
                patch.object(httpx, "Client", return_value=client_cm), \
                patch("app.services.llm_service.extract_transactions_groq", return_value=[]) as groq:
            facade.extract_transactions("Spent 250 on coffee")
            groq.assert_called_once()
        self.assertEqual(client_cm.__enter__.return_value.post.call_count, 1)

    def test_strict_mode_declines_without_groq(self):
        with patch.object(settings, "extraction_provider", "sie"), \
                patch.object(settings, "sie_api_key", None), \
                patch.object(settings, "sie_fallback_to_groq", False), \
                patch("app.services.llm_service.extract_transactions_groq") as groq:
            with self.assertRaises(facade.ExtractionUnavailable):
                facade.extract_transactions("Spent 250 on coffee")
            groq.assert_not_called()

    def test_abbreviated_amount_rejected_even_if_sie_parses_number(self):
        payload = {"items": [{"data": {"transaction_type": "expense", "amount": "2",
                                       "currency": "INR", "purpose": "laptop", "category": "shopping"}}]}
        client_cm = MagicMock()
        client_cm.__enter__.return_value.post.return_value = _mock_response(200, payload)

        with patch.object(settings, "sie_api_key", "sk-sie-test"), \
                patch.object(httpx, "Client", return_value=client_cm):
            with self.assertRaises(ValueError):
                sie.extract_sie_transactions("Spent 2k on laptop")


if __name__ == "__main__":
    unittest.main(verbosity=2)
