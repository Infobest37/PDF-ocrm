# -*- coding: utf-8 -*-
"""К-61: модель в веб — формулировка поверх проверенных листов.

Модель (ml.km00.ru) только формулирует ответ по топ-листам выдачи:
поиск, цитаты, отказы и уточнения остаются на правилах. Любой сбой
модели (нет ключа, таймаут, ошибка сервера) → обычный экстрактивный
ответ. Ключ — только из переменной окружения PDFGRAPH_WEB_MODEL_KEY.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from conftest import FX_DOCUMENT, FX_TEXT_47, populate  # noqa: E402
from pdfgraph.answer import Answer, Claim  # noqa: E402
from pdfgraph.query import Fragment  # noqa: E402
from pdfgraph.store import Store  # noqa: E402
import pdfgraph.rag_fusion as rag_fusion  # noqa: E402

from pdfgraph.web.app import create_app  # noqa: E402

#: Дословный кусок листа 47 — цитата модели подтверждается машинно.
QUOTE_OK = "АВАРИЙНЫЙ ПЕРЕНОСНОЙ РАДИОМАЯК ПАРМ-406А"
PROSE_OK = (f"На вертолёте стоит «{QUOTE_OK}» "
            "(РТЭ кн.1, лист 47).")
NOTE = "Сформулировано моделью"
UNVERIFIED = "[НЕ ПОДТВЕРЖДЕНО]"


def make_store(tmp_path):
    store_path = tmp_path / "graph.db"
    store = Store(str(store_path))
    populate(store)
    store.close()
    return str(store_path)


def make_answer() -> Answer:
    fragment = Fragment(document=FX_DOCUMENT, page=47,
                        system_code="023.00.00", subsystem_code="023.11.30",
                        snippet=FX_TEXT_47, char_start=0,
                        char_end=len(FX_TEXT_47), score=1.0, kind="text")
    return Answer(question="вопрос",
                  claims=[Claim(text=FX_TEXT_47, evidence=[0])],
                  fragments=[fragment])


def make_client(tmp_path, ask_fn):
    from fastapi.testclient import TestClient

    return TestClient(create_app(make_store(tmp_path), ask_fn=ask_fn))


def ask_payload(client, question="вопрос") -> dict:
    response = client.post("/api/ask", json={"question": question})
    assert response.status_code == 200
    return response.json()


def test_formulation_first_when_answer(tmp_path, monkeypatch):
    """Ответ есть и ключ задан — первым блоком идёт формулировка модели."""
    monkeypatch.setenv("PDFGRAPH_WEB_MODEL_KEY", "test-key")
    monkeypatch.setattr(rag_fusion, "_call_llm",
                        lambda settings, messages: PROSE_OK)
    payload = ask_payload(make_client(tmp_path, lambda *a: make_answer()))
    assert payload["status"] == "answer"
    assert payload["claims"][0]["text"].startswith(NOTE)
    assert PROSE_OK in payload["claims"][0]["text"]
    assert UNVERIFIED not in payload["claims"][0]["text"]
    # Остальной ответ не изменился: цитаты те же и подтверждены.
    assert payload["claims"][1]["text"] == FX_TEXT_47
    assert payload["citations"][0]["page"] == 47
    assert payload["verified"] is True


def test_fallback_on_model_failure(tmp_path, monkeypatch):
    """Сбой модели — обычный экстрактивный ответ без формулировки."""
    monkeypatch.setenv("PDFGRAPH_WEB_MODEL_KEY", "test-key")

    def broken(settings, messages):
        raise RuntimeError("сервер недоступен")

    monkeypatch.setattr(rag_fusion, "_call_llm", broken)
    payload = ask_payload(make_client(tmp_path, lambda *a: make_answer()))
    assert payload["status"] == "answer"
    assert payload["claims"][0]["text"] == FX_TEXT_47
    assert NOTE not in payload["claims"][0]["text"]
    assert payload["verified"] is True


def test_no_key_no_model_call(tmp_path, monkeypatch):
    """Без ключа слой выключен: модель не вызывается, ответ обычный."""
    monkeypatch.delenv("PDFGRAPH_WEB_MODEL_KEY", raising=False)

    def spy(settings, messages):
        raise AssertionError("модель вызвана без ключа")

    monkeypatch.setattr(rag_fusion, "_call_llm", spy)
    payload = ask_payload(make_client(tmp_path, lambda *a: make_answer()))
    assert payload["claims"][0]["text"] == FX_TEXT_47
    assert payload["verified"] is True


def test_unverified_quote_marked(tmp_path, monkeypatch):
    """Цитата, которой нет на листе, помечается [НЕ ПОДТВЕРЖДЕНО]."""
    monkeypatch.setenv("PDFGRAPH_WEB_MODEL_KEY", "test-key")
    prose = "Маяк «ВЫДУМАННЫЙ ТЕКСТ КОТОРОГО НЕТ НА ЛИСТЕ» стоит слева."
    monkeypatch.setattr(rag_fusion, "_call_llm",
                        lambda settings, messages: prose)
    payload = ask_payload(make_client(tmp_path, lambda *a: make_answer()))
    assert payload["claims"][0]["text"].startswith(NOTE)
    assert UNVERIFIED in payload["claims"][0]["text"]


def test_no_model_call_on_refusal(tmp_path, monkeypatch):
    """Отказ и уточнение — на правилах, модель не вызывается."""
    monkeypatch.setenv("PDFGRAPH_WEB_MODEL_KEY", "test-key")
    calls = []

    def spy(settings, messages):
        calls.append(1)
        return PROSE_OK

    monkeypatch.setattr(rag_fusion, "_call_llm", spy)
    refusal = Answer(question="вопрос", claims=[], fragments=[],
                     refusal=True, reason="нет подтверждений в документах")
    payload = ask_payload(make_client(tmp_path, lambda *a: refusal))
    assert payload["status"] == "refusal"
    assert not calls


def test_no_model_call_on_clarify(tmp_path, monkeypatch):
    monkeypatch.setenv("PDFGRAPH_WEB_MODEL_KEY", "test-key")
    calls = []

    def spy(settings, messages):
        calls.append(1)
        return PROSE_OK

    monkeypatch.setattr(rag_fusion, "_call_llm", spy)
    clarify = make_answer()
    clarify.clarification = {"question": "уточните", "options": []}
    payload = ask_payload(make_client(tmp_path, lambda *a: clarify))
    assert payload["status"] == "clarify"
    assert not calls


def test_model_settings_from_env(monkeypatch):
    """Настройки слоя: ключ обязателен, адрес и модель — по умолчанию."""
    monkeypatch.delenv("PDFGRAPH_WEB_MODEL_KEY", raising=False)
    assert rag_fusion.web_model_settings() is None
    monkeypatch.setenv("PDFGRAPH_WEB_MODEL_KEY", " test-key ")
    settings = rag_fusion.web_model_settings()
    assert settings is not None
    assert settings.api_key == "test-key"
    assert settings.base_url == "https://ml.km00.ru:8443/v1"
    assert settings.model == "deepseek-v4.1-flash:1017"
    monkeypatch.setenv("PDFGRAPH_WEB_MODEL_NAME", "glm-5.3-flash")
    settings = rag_fusion.web_model_settings()
    assert settings is not None and settings.model == "glm-5.3-flash"
