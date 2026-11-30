from __future__ import annotations

import json
import logging
import re
from typing import Any, Literal, Protocol, TypedDict

import httpx

from closer.services.normalize import normalize_term

logger = logging.getLogger(__name__)

PaymentKey = Literal["prepay", "postpay", "split"]

_TERM_HINTS = (
    "до ",
    "срок",
    "конец",
    "к ",
    "недел",
    "месяц",
    "дн ",
    "дней",
    "январ",
    "феврал",
    "март",
    "апрел",
    "мая",
    "июн",
    "июл",
    "август",
    "сентябр",
    "октябр",
    "ноябр",
    "декабр",
)


class ExtractResult(TypedDict, total=False):
    supported: bool
    reason: str
    services: str | None
    term: str | None
    price: int | None
    payment: PaymentKey | None


class LLMClient(Protocol):
    async def classify_and_extract(self, user_text: str) -> ExtractResult: ...


def _looks_like_term(text: str) -> bool:
    low = text.lower()
    if re.search(r"\d{1,2}\.\d{1,2}\.\d{2,4}", text):
        return True
    return any(h in low for h in _TERM_HINTS)


def _extract_services(text: str) -> str | None:
    low = text.lower().strip()
    if len(low) < 4:
        return None
    if "логотип" in low:
        return "разработке логотипа"
    if "уборк" in low:
        return "уборке помещения"
    if any(
        w in low
        for w in (
            "сдела",
            "окаж",
            "выполн",
            "разработ",
            "дизайн",
            "монтаж",
            "ремонт",
            "консульт",
            "услуг",
        )
    ):
        return text.strip()[:500]
    if len(text.strip()) >= 12:
        return text.strip()[:500]
    return None


class FakeLLM:
    """Deterministic stub until GigaChat credentials are available."""

    async def classify_and_extract(self, user_text: str) -> ExtractResult:
        text = user_text.lower()
        unsupported_hints = (
            "купить",
            "продать",
            "товар",
            "авто",
            "квартиру",
            "недвижим",
            "аренд",
            "аренду",
            "ипотек",
        )
        if any(h in text for h in unsupported_hints):
            return {"supported": False, "reason": "unsupported_deal_type"}

        price_match = re.search(r"(\d[\d\s]{2,})", user_text.replace("\u00a0", " "))
        price = int(re.sub(r"\s", "", price_match.group(1))) if price_match else None

        payment: PaymentKey | None = None
        if "после" in text and "акт" in text:
            payment = "postpay"
        elif "50" in text or "половин" in text or "аванс" in text or "вперёд" in text or "вперед" in text:
            payment = "split"
        elif "после подпис" in text and "договор" in text:
            payment = "prepay"

        services = _extract_services(user_text)
        term = normalize_term(user_text) if _looks_like_term(user_text) else None
        if term and len(term) < 3:
            term = None

        out: ExtractResult = {"supported": True}
        if services:
            out["services"] = services
        if term:
            out["term"] = term
        if price is not None:
            out["price"] = price
        if payment:
            out["payment"] = payment
        return out


class GigaChatClient:
    """GigaChat Lite via Sber API (enabled when GIGACHAT_AUTH_KEY is set)."""

    def __init__(self, auth_key: str) -> None:
        self._auth_key = auth_key

    async def classify_and_extract(self, user_text: str) -> ExtractResult:
        # Minimal wiring: OAuth + chat/completions to be filled when key is available.
        async with httpx.AsyncClient(timeout=60.0) as client:
            _ = client  # placeholder for stage 2
        logger.warning("GigaChatClient: API not implemented, using FakeLLM extraction")
        return await FakeLLM().classify_and_extract(user_text)


def get_llm_client(auth_key: str | None) -> LLMClient:
    if auth_key:
        return GigaChatClient(auth_key)
    return FakeLLM()