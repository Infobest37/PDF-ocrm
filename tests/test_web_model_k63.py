# -*- coding: utf-8 -*-
"""К-63: пометка [НЕ ПОДТВЕРЖДЕНО] и видимый сбой модели.

Пометка ставится только на длинные цитаты (>= 30 знаков) и не ставится
на служебную фразу модели «В предоставленных листах ответа нет». Если
ключ задан, а вызов модели упал, последний блок claims сообщает об этом;
без ключа строки нет (слой выключен молча).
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

UNVERIFIED = "[НЕ ПОДТВЕРЖДЕНО]"
NOTICE = "не ответила"
ABSENT = "В предоставленных листах ответа нет"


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


def ask_payload(tmp_path, ask_fn):
    from fastapi.testclient import TestClient

    client = TestClient(create_app(make_store(tmp_path), ask_fn=ask_fn))
    response = client.post("/api/ask", json={"question": "вопрос"})
    assert response.status_code == 200
    return response.json()


def pool() -> str:
    return rag_fusion._web_squash(FX_TEXT_47)


def test_short_quote_not_marked():
    """Короткая цитата-обозначение (< 30 знаков) пометки не получает."""
    prose = "На листе указан индикатор «ИН-4» автопилота."
    assert UNVERIFIED not in rag_fusion._mark_unverified_quotes(
        prose, pool())


def test_long_quote_marked():
    """Длинная цитата, которой нет на листе, помечается."""
    prose = ("Маяк «ВЫДУМАННЫЙ ДЛИННЫЙ ТЕКСТ КОТОРОГО ТОЧНО НЕТ "
             "НА ЛИСТЕ» стоит слева.")
    marked = rag_fusion._mark_unverified_quotes(prose, pool())
    assert UNVERIFIED in marked


def test_absent_phrase_not_marked():
    """Служебная фраза модели пометки не получает."""
    prose = f"По выдержкам ответа нет: «{ABSENT}»."
    assert UNVERIFIED not in rag_fusion._mark_unverified_quotes(
        prose, pool())


def test_failure_notice_visible(tmp_path, monkeypatch):
    """Ключ задан, вызов упал — последний блок сообщает «модель не
    ответила», обычный ответ стоит первым без изменений."""
    monkeypatch.setenv("PDFGRAPH_WEB_MODEL_KEY", "test-key")

    def broken(settings, messages):
        raise RuntimeError("сервер недоступен")

    monkeypatch.setattr(rag_fusion, "_call_llm", broken)
    payload = ask_payload(tmp_path, lambda *a: make_answer())
    assert payload["claims"][0]["text"] == FX_TEXT_47
    assert NOTICE in payload["claims"][-1]["text"]
    assert payload["verified"] is True


def test_no_key_no_notice(tmp_path, monkeypatch):
    """Без ключа слой выключен молча: строки о сбое нет."""
    monkeypatch.delenv("PDFGRAPH_WEB_MODEL_KEY", raising=False)
    payload = ask_payload(tmp_path, lambda *a: make_answer())
    assert len(payload["claims"]) == 1
    assert payload["claims"][0]["text"] == FX_TEXT_47
