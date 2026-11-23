# -*- coding: utf-8 -*-
"""Ф2.1: веб-каркас — чат, /api/ask, PDF.js-открытие листа, web.log.

Фикстура — канонический граф conftest (РТЭ кн.1, листы 47/48/12) плюс
минимальный PDF-файл для эндпоинта /doc/…/page/N. Clarify проверяется
через инъекцию ask_fn (продакшн-цепочка clarify зависит от базы).
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import json

import pytest

from conftest import FX_DOCUMENT, populate
from pdfgraph.answer import Answer, Claim, Fragment
from pdfgraph.web.app import create_app

MINIMAL_PDF = b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\n%%EOF\n"


def make_client(tmp_path, ask_fn=None):
    """Store канонического графа + минимальный PDF + TestClient."""
    from fastapi.testclient import TestClient

    store_path = tmp_path / "graph.db"
    store = Store(str(store_path))
    populate(store)
    store.close()
    pdf_dir = tmp_path / "pdfs"
    pdf_dir.mkdir()
    (pdf_dir / FX_DOCUMENT).write_bytes(MINIMAL_PDF)
    app = create_app(str(store_path), pdf_dir=str(pdf_dir),
                     ask_fn=ask_fn)
    return TestClient(app), str(store_path)


from pdfgraph.store import Store  # noqa: E402  (после sys.path)


def _frag(document: str = FX_DOCUMENT, page: int = 47) -> Fragment:
    return Fragment(document=document, page=page, system_code="023.00.00",
                    subsystem_code="023.11.30", snippet="текст",
                    char_start=0, char_end=5, score=1.0, kind="text")


# --- Страница ----------------------------------------------------------------


def test_index_page_three_columns(tmp_path):
    client, _ = make_client(tmp_path)
    response = client.get("/")
    assert response.status_code == 200
    html = response.text
    for marker in ("col-types", "col-chat", "col-viewer",
                   "ask-form", "ask-input"):
        assert marker in html, marker


# --- /api/ask: ответ, отказ, уточнение ---------------------------------------


def test_ask_answer_with_citation(tmp_path):
    client, store_path = make_client(tmp_path)
    response = client.post("/api/ask",
                           json={"question": "радиомаяк ПАРМ-406А"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "answer"
    assert payload["exit_code"] == 0
    assert payload["citations"]
    citation = payload["citations"][0]
    assert citation["document"] == FX_DOCUMENT
    assert citation["page"] == 47
    from urllib.parse import unquote
    assert unquote(citation["link"]).endswith(
        f"/doc/{FX_DOCUMENT}/page/47")
    assert citation["ok"] is True
    # Поля документа Ф0.3в присутствуют (пусто — documents не заполнен).
    assert citation["doc_layer"] == ""
    assert "neighbors" in payload
    assert payload["applicability_warning"] == ""


def test_ask_refusal_without_open_button(tmp_path):
    client, _ = make_client(tmp_path)
    response = client.post(
        "/api/ask", json={"question":
                          "инструкция по ремонту автомобилей ВАЗ"})
    payload = response.json()
    assert payload["status"] == "refusal"
    assert payload["exit_code"] == 1
    assert payload["reason"]
    assert payload["citations"] == []


def test_ask_clarify_with_options(tmp_path):
    def fake_ask(store, question, aircraft_type):
        return Answer(question=question, claims=[],
                      fragments=[_frag()],
                      clarification={
                          "decision": "clarify",
                          "question": "Уточните вариант",
                          "reason": "тема найдена, конкретики нет",
                          "options": [
                              {"id": "1", "label": "Вариант один",
                               "document": FX_DOCUMENT, "page": 47},
                          ],
                      })

    client, _ = make_client(tmp_path, ask_fn=fake_ask)
    response = client.post("/api/ask", json={"question": "давление 118.00"})
    payload = response.json()
    assert payload["status"] == "clarify"
    assert payload["exit_code"] == 3
    assert payload["options"][0]["label"] == "Вариант один"
    assert payload["options"][0]["document"] == FX_DOCUMENT


# --- К-1: сессия уточнений — новый вопрос и потерянная сессия ------------------


def test_new_question_resets_clarification_topic(tmp_path):
    """К-1: новый вопрос с тем же session_id начинает новую тему.

    Последовательность из прогона агента: «тарировка» → уточнение →
    «Монтаж датчика ДС-11» (без selected_option, но с тем же session_id)
    → выбор варианта. Запрос, ушедший в поиск после выбора, обязан
    содержать ДС-11 и не содержать тему прошлого уточнения.
    """
    calls: list[str] = []

    def scripted_ask(store, question, aircraft_type):
        calls.append(question)
        if len(calls) > 2:
            return Answer(question=question, claims=[], fragments=[_frag()])
        term = "тарировка" if len(calls) == 1 else "ДС-11"
        return Answer(
            question=question, claims=[], fragments=[_frag()],
            clarification={
                "decision": "clarify",
                "question": "Уточните изделие",
                "reason": "несколько вариантов",
                "options": [{
                    "id": "1", "label": f"Вариант {term}",
                    "fragment_ids": [0], "query_terms": [term],
                }],
            })

    client, _ = make_client(tmp_path, ask_fn=scripted_ask)
    first = client.post("/api/ask", json={"question": "тарировка"}).json()
    assert first["status"] == "clarify"
    session_id = first["session_id"]

    second = client.post("/api/ask", json={
        "question": "Монтаж датчика ДС-11",
        "session_id": session_id}).json()
    assert second["status"] == "clarify", second

    third = client.post("/api/ask", json={
        "question": "1", "session_id": session_id,
        "selected_option": "1"}).json()
    assert third["status"] == "answer", third
    assert "ДС-11" in calls[-1]
    assert "тарировка" not in calls[-1].casefold()


def test_selected_option_without_session_reports_lost_session(tmp_path):
    """К-1: выбор варианта без живой сессии — отказ, а не поиск по ярлыку.

    Сессии нет (перезапуск сервера, чужая вкладка) — искать по одному
    тексту кнопки нельзя: инженер получает «Сессия потеряна, повторите
    вопрос.», поиск не запускается. В web.log такой случай пишется
    исходом session-lost, чтобы не путать с настоящим отказом.
    """
    calls: list[str] = []

    def scripted_ask(store, question, aircraft_type):
        calls.append(question)
        return Answer(question=question, claims=[], fragments=[_frag()])

    client, store_path = make_client(tmp_path, ask_fn=scripted_ask)
    payload = client.post("/api/ask", json={
        "question": "1", "session_id": "нет-такой-сессии",
        "selected_option": "1"}).json()
    assert payload["status"] == "refusal"
    assert payload["exit_code"] == 1
    assert "Сессия потеряна" in payload["reason"]
    assert payload["citations"] == []
    assert calls == []          # поиска по одному ярлыку не было
    log = Path(store_path).with_name("web.log").read_text(encoding="utf-8")
    assert "outcome=session-lost" in log


def test_new_dialog_button_resets_session(tmp_path):
    """К-1: sessionId живёт в sessionStorage, кнопка сбрасывает диалог."""
    client, _ = make_client(tmp_path)
    html = client.get("/").text
    assert 'id="new-dialog"' in html
    app_js = (REPO_ROOT / "pdfgraph" / "web" / "static" /
              "app.js").read_text(encoding="utf-8")
    assert "session_id: sessionId" in app_js
    assert 'sessionId = ""' in app_js
    assert "removeItem(SESSION_KEY)" in app_js


# --- К-21: шаг выбора книги двигателя ----------------------------------------

BOOK_OPTIONS = [
    {"id": "1", "label": "ТВ3-117", "engine": "ТВ3-117",
     "fragment_ids": [], "query_terms": ["ТВ3-117"]},
    {"id": "2", "label": "АИ-9В", "engine": "АИ-9В",
     "fragment_ids": [], "query_terms": ["АИ-9В"]},
]


def _fake_engine_answer(question: str) -> Answer:
    """Ответ веба на шаге «выбор книги двигателя» (цитат нет)."""
    return Answer(
        question=question, claims=[], fragments=[],
        engine_choice={
            "decision": "ask_engine",
            "question": "Уточните двигатель: ТВ3-117 / АИ-9В",
            "reason": "книга двигателя не названа",
            "options": [dict(option) for option in BOOK_OPTIONS],
        })


def test_ask_engine_choice_status_code_3_and_book_in_filter(tmp_path,
                                                            monkeypatch):
    """К-21: шаг выбора книги — исход ask_engine, цитат нет, книга в фильтр.

    Штатная цепочка подменена, чтобы увидеть параметр ``engine``: веб
    передаёт его только ей, а подставленному ``ask_fn`` — нет (иначе
    трёхаргументные заглушки прежних тестов падают).
    """
    import pdfgraph.web.app as web_app

    seen: list[str] = []

    def fake_ask(_store, question, _aircraft_type, engine=None):
        seen.append(engine or "")
        if engine:
            return Answer(question=question, claims=[], fragments=[])
        return _fake_engine_answer(question)

    monkeypatch.setattr(web_app, "_production_ask", fake_ask)
    monkeypatch.setattr(web_app, "_PRODUCTION_ASK", fake_ask)
    client, _ = make_client(tmp_path)  # ask_fn=None — производственная цепочка
    question = "порядок регулировки давления масла в двигателе"

    first = client.post("/api/ask", json={"question": question}).json()
    assert first["status"] == "ask_engine"
    assert first["exit_code"] == 3
    assert first["engine_choice"]["question"] == (
        "Уточните двигатель: ТВ3-117 / АИ-9В")
    assert [option["label"] for option in first["options"]] == [
        "ТВ3-117", "АИ-9В"]
    # Шаг выбора — не ответ: цитат и пунктов нет.
    assert first["citations"] == []
    assert first["claims"] == []
    assert "clarify" not in first

    second = client.post("/api/ask", json={
        "question": "1", "session_id": first["session_id"],
        "selected_option": "1"}).json()
    # Книга ушла фильтром, текст вопроса не изменился.
    assert seen == ["", "ТВ3-117"]
    assert second["status"] == "answer"
    assert second["exit_code"] == 0
    assert second["engine_choice"] is None


def test_app_js_retires_used_step_options():
    """К-21: кнопки отработанного шага гасятся после клика.

    Живой прогон 20.11.2026: кнопка выбора книги оставалась активной, и
    повторный клик уходил на сервер вторым выбором — ответ «Сессия
    потеряна, повторите вопрос.» (вариантов у уточнения уже нет).
    """
    app_js = (REPO_ROOT / "pdfgraph" / "web" / "static" /
              "app.js").read_text(encoding="utf-8")
    assert "function retireOptions" in app_js
    assert "button.disabled = true" in app_js
    assert "liveOptions = options" in app_js
    assert app_js.count("retireOptions()") >= 2


def test_ask_engine_choice_logged_with_own_outcome(tmp_path, monkeypatch):
    """К-21: в web.log исход шага — ``ask_engine``, не ``answer``."""
    import pdfgraph.web.app as web_app

    def fake_ask(_store, question, _aircraft_type, engine=None):
        return _fake_engine_answer(question)

    monkeypatch.setattr(web_app, "_production_ask", fake_ask)
    monkeypatch.setattr(web_app, "_PRODUCTION_ASK", fake_ask)
    client, store_path = make_client(tmp_path)
    payload = client.post("/api/ask", json={"question": "масло в двигателе"}).json()
    assert payload["status"] == "ask_engine"
    log_text = (Path(store_path).with_name("web.log")
                .read_text(encoding="utf-8"))
    assert "outcome=ask_engine" in log_text


# --- /doc/…/page/N ------------------------------------------------------------


def test_doc_page_serves_pdf(tmp_path):
    client, _ = make_client(tmp_path)
    response = client.get(f"/doc/{FX_DOCUMENT}/page/47")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/pdf")
    assert response.content.startswith(b"%PDF")


def test_doc_page_missing_file(tmp_path):
    client, _ = make_client(tmp_path)
    response = client.get("/doc/Несуществующий.pdf/page/1")
    assert response.status_code == 404
    assert "PDF" in response.json()["detail"]


def test_doc_page_without_pdf_dir(tmp_path):
    from fastapi.testclient import TestClient

    store_path = tmp_path / "graph.db"
    store = Store(str(store_path))
    populate(store)
    store.close()
    client = TestClient(create_app(str(store_path), pdf_dir=str(
        tmp_path / "нет_такой")))
    response = client.get(f"/doc/{FX_DOCUMENT}/page/47")
    assert response.status_code == 404
    assert "PDFGRAPH_PDF_DIR" in response.json()["detail"]


# --- web.log ------------------------------------------------------------------


def test_web_log_written(tmp_path):
    client, store_path = make_client(tmp_path)
    client.post("/api/ask", json={"question": "радиомаяк ПАРМ-406А"})
    log = Path(store_path).with_name("web.log")
    assert log.is_file()
    content = log.read_text(encoding="utf-8")
    assert "радиомаяк ПАРМ-406А" in content
    assert "answer" in content


def test_web_log_records_resolved_query(tmp_path):
    """К-1: в web.log — итоговый запрос, а не только текст кнопки.

    Выбор варианта уточнения ищет по обогащённому запросу; журнал обязан
    показывать именно его, иначе разбор промахов видит «ТВ3-117» без темы.
    """
    calls: list[str] = []

    def scripted_ask(store, question, aircraft_type):
        calls.append(question)
        if len(calls) == 1:
            return Answer(
                question=question, claims=[], fragments=[_frag()],
                clarification={
                    "decision": "clarify", "question": "Уточните изделие",
                    "reason": "несколько вариантов",
                    "options": [{"id": "1", "label": "ТВ3-117",
                                 "fragment_ids": [0],
                                 "query_terms": ["ТВ3-117"]}],
                })
        return Answer(question=question, claims=[], fragments=[_frag()])

    client, store_path = make_client(tmp_path, ask_fn=scripted_ask)
    first = client.post("/api/ask",
                        json={"question": "давление масла"}).json()
    client.post("/api/ask", json={"question": "ТВ3-117",
                                  "session_id": first["session_id"],
                                  "selected_option": "1"})
    log = Path(store_path).with_name("web.log").read_text(encoding="utf-8")
    assert "давление масла ТВ3-117" in log

