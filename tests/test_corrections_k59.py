# -*- coding: utf-8 -*-
"""К-59: память исправлений — отзыв «Это не то» поднимает правильный лист.

Фикстура — канонический граф conftest (РТЭ кн.1, листы 47/48/12).
Журнал feedback.jsonl пишется рядом с тестовой базой вручную.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from conftest import FX_DOCUMENT, FX_TEXT_12, FX_TEXT_47, populate  # noqa: E402
from pdfgraph.answer import Answer, Claim  # noqa: E402
from pdfgraph.query import Fragment  # noqa: E402
from pdfgraph.store import Store  # noqa: E402
from pdfgraph.verify import all_verified, verify_citations  # noqa: E402
from pdfgraph.corrections import (apply_memory, load_corrections,  # noqa: E402
                                  parse_correct_sheet)

MARKER = "Уточнено по отзыву инженера"


def make_store(tmp_path):
    store_path = tmp_path / "graph.db"
    store = Store(str(store_path))
    populate(store)
    return store, str(store_path)


def write_feedback(db_path: str, entries: list[dict]) -> None:
    path = Path(db_path).with_name("feedback.jsonl")
    with path.open("w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def make_fragment(page: int, text: str, score: float = 1.0) -> Fragment:
    return Fragment(document=FX_DOCUMENT, page=page, system_code="023.00.00",
                    subsystem_code="", snippet=text, char_start=0,
                    char_end=len(text), score=score, kind="text")


def make_answer(page: int = 47, text: str = FX_TEXT_47) -> Answer:
    fragment = make_fragment(page, text)
    return Answer(question="вопрос",
                  claims=[Claim(text=text, evidence=[0])],
                  fragments=[fragment])


# --- разбор correct_sheet -----------------------------------------------------


def test_parse_correct_sheet_basic():
    assert parse_correct_sheet(f"{FX_DOCUMENT} л. 12") == (FX_DOCUMENT, 12)


def test_parse_correct_sheet_garbage():
    assert parse_correct_sheet("просто текст") is None
    assert parse_correct_sheet("") is None
    assert parse_correct_sheet(None) is None


def test_parse_correct_sheet_document_with_numbers():
    doc = "РТЭ Ми-8МТВ-1 кн. 4 (файл от 19.06.2023).pdf"
    assert parse_correct_sheet(f"{doc} л. 242") == (doc, 242)


def test_parse_correct_sheet_live_formats():
    """Живые записи feedback.jsonl (05/19.11.2026): «лист N», хвост
    «· код …», лист в комментарии."""
    doc = "РТЭ Ми-8МТВ-1 кн. 3 (изм. от 13.12.2024).pdf"
    assert parse_correct_sheet(f"{doc} лист 244") == (doc, 244)
    assert parse_correct_sheet(f"{doc} лист 244 · код 028.00.00") == \
        (doc, 244)
    no_pdf = "Двигатель ТВ3-117 078.00.5700 РЭ1 книга_1 (изм. от 05.03.2026)"
    assert parse_correct_sheet(no_pdf, "страница 39") == (no_pdf, 39)


# --- чтение журнала -----------------------------------------------------------


def test_load_corrections_last_wins(tmp_path):
    _store, db_path = make_store(tmp_path)
    write_feedback(db_path, [
        {"question": "вопрос", "correct_sheet": f"{FX_DOCUMENT} л. 47"},
        {"question": "вопрос", "correct_sheet": f"{FX_DOCUMENT} л. 12"},
        {"question": "другой"},  # без correct_sheet — не память
    ])
    corrections = load_corrections(db_path)
    assert len(corrections) == 1
    correction = next(iter(corrections.values()))
    assert (correction.document, correction.page) == (FX_DOCUMENT, 12)


def test_load_corrections_no_file(tmp_path):
    _store, db_path = make_store(tmp_path)
    assert load_corrections(db_path) == {}


# --- подъём листа -------------------------------------------------------------


def test_memory_lifts_sheet_over_answer(tmp_path):
    store, db_path = make_store(tmp_path)
    try:
        write_feedback(db_path, [{
            "question": "вопрос про гидроагрегат",
            "correct_sheet": f"{FX_DOCUMENT} л. 12"}])
        answer = make_answer()  # лидер — лист 47
        lifted = apply_memory(store, db_path, "вопрос про гидроагрегат", answer)
        assert (lifted.fragments[0].document, lifted.fragments[0].page) == \
            (FX_DOCUMENT, 12)
        assert FX_TEXT_12 in lifted.claims[0].text
        assert lifted.claims[0].answer_text.startswith(MARKER)
        # Ошибочный ответ убран: осталась только цитата с запомненного
        # листа — старые пункты внизу не мозолят глаз (живая приёмка
        # 29.11: «ответ выглядит не красиво и не понятно»).
        assert len(lifted.claims) == 1
        assert len(lifted.fragments) == 1
        checks = verify_citations(lifted, store)
        assert all_verified(checks)
    finally:
        store.close()


def test_memory_window_wide_and_display_cleaned(tmp_path):
    """Окно цитаты шире 600 знаков; показ склеивает OCR-переносы
    «сиг-\\nнал» → «сигнал» (claim.text при этом дословный)."""
    from pdfprepare.normalize import normalize_for_search

    store, db_path = make_store(tmp_path)
    try:
        body = "ДЕФЕКТ 01. ОТСУТСТВУЕТ НАПРЯЖЕНИЕ.\n" + \
            "Проверьте цепь пита-\nния. " + "Длинный текст таблицы. " * 80
        store.upsert_page(FX_DOCUMENT, 50, "Ми-8МТВ", "024.00.00", "",
                          body, normalize_for_search(body))
        write_feedback(db_path, [{
            "question": "вопрос про дефект",
            "correct_sheet": f"{FX_DOCUMENT} л. 50",
            "comment": "таблица на этом листе"}])
        lifted = apply_memory(store, db_path, "вопрос про дефект",
                              make_answer())
        claim = lifted.claims[0]
        assert len(claim.text) > 600  # окно шире прежнего
        assert "пита-\nния" in claim.text  # цитата дословная
        assert "питания" in claim.answer_text  # показ склеен
        assert "пита-\nния" not in claim.answer_text
        assert "таблица на этом листе" in claim.answer_text  # комментарий
        assert all_verified(verify_citations(lifted, store))
    finally:
        store.close()


def test_memory_turns_refusal_into_answer(tmp_path):
    store, db_path = make_store(tmp_path)
    try:
        write_feedback(db_path, [{
            "question": "что на листе двенадцать",
            "correct_sheet": f"{FX_DOCUMENT} л. 12"}])
        refusal = Answer(question="что на листе двенадцать", claims=[],
                         fragments=[], refusal=True, reason="не нашёл")
        lifted = apply_memory(store, db_path, "что на листе двенадцать",
                              refusal)
        assert not lifted.refusal
        assert lifted.fragments[0].page == 12
        assert all_verified(verify_citations(lifted, store))
    finally:
        store.close()


def test_memory_matches_normalized_question(tmp_path):
    """Совпадение после normalize_for_search: регистр и ё неважны."""
    store, db_path = make_store(tmp_path)
    try:
        write_feedback(db_path, [{
            "question": "Вопрос про ГИДРОАГРЕГАТ",
            "correct_sheet": f"{FX_DOCUMENT} л. 12"}])
        answer = make_answer()
        lifted = apply_memory(store, db_path, "вопрос про гидроагрегат",
                              answer)
        assert lifted.fragments[0].page == 12
    finally:
        store.close()


def test_memory_noop_without_journal(tmp_path):
    store, db_path = make_store(tmp_path)
    try:
        answer = make_answer()
        lifted = apply_memory(store, db_path, "вопрос", answer)
        assert lifted is answer
    finally:
        store.close()


def test_memory_ignores_phantom_sheet(tmp_path):
    """Листа/документа из отзыва нет в базе — ответ не меняется."""
    store, db_path = make_store(tmp_path)
    try:
        write_feedback(db_path, [
            {"question": "вопрос", "correct_sheet": "Чужой.pdf л. 1"},
            {"question": "вопрос", "correct_sheet": f"{FX_DOCUMENT} л. 999"},
        ])
        answer = make_answer()
        assert apply_memory(store, db_path, "вопрос", answer) is answer
    finally:
        store.close()


def test_memory_skips_clarification_and_engine_choice(tmp_path):
    store, db_path = make_store(tmp_path)
    try:
        write_feedback(db_path, [{
            "question": "вопрос",
            "correct_sheet": f"{FX_DOCUMENT} л. 12"}])
        clarify = make_answer()
        clarify.clarification = {"question": "уточните", "options": []}
        assert apply_memory(store, db_path, "вопрос", clarify) is clarify
        engine = make_answer()
        engine.engine_choice = {"decision": "question", "options": []}
        assert apply_memory(store, db_path, "вопрос", engine) is engine
    finally:
        store.close()


def test_memory_noop_when_sheet_already_leader(tmp_path):
    store, db_path = make_store(tmp_path)
    try:
        write_feedback(db_path, [{
            "question": "вопрос",
            "correct_sheet": f"{FX_DOCUMENT} л. 12"}])
        answer = make_answer(page=12, text=FX_TEXT_12)
        assert apply_memory(store, db_path, "вопрос", answer) is answer
    finally:
        store.close()


def test_memory_resolves_missing_pdf_suffix(tmp_path):
    """Имя файла в отзыве без «.pdf» — память находит документ."""
    store, db_path = make_store(tmp_path)
    try:
        write_feedback(db_path, [{
            "question": "вопрос",
            "correct_sheet": f"{FX_DOCUMENT[:-4]} лист 12"}])
        answer = make_answer()
        lifted = apply_memory(store, db_path, "вопрос", answer)
        assert lifted.fragments[0].document == FX_DOCUMENT
        assert lifted.fragments[0].page == 12
    finally:
        store.close()


# --- веб: отзыв → повторный вопрос --------------------------------------------


def test_web_feedback_then_ask_lifts_sheet(tmp_path):
    from fastapi.testclient import TestClient

    from pdfgraph.web.app import create_app

    _store, db_path = make_store(tmp_path)
    _store.close()

    def fake_ask(store, question, aircraft_type):
        return make_answer()  # лидер — лист 47, промах

    client = TestClient(create_app(db_path, ask_fn=fake_ask))
    client.post("/api/feedback", json={
        "question": "вопрос", "status": "answer",
        "sheets": [{"document": FX_DOCUMENT, "page": 47}],
        "correct_sheet": f"{FX_DOCUMENT} л. 12"})
    response = client.post("/api/ask", json={"question": "вопрос"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["citations"][0]["page"] == 12
    assert payload["citations"][0]["ok"] is True
    assert MARKER in payload["claims"][0]["text"]
    assert payload["verified"] is True
