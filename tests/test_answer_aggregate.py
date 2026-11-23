# -*- coding: utf-8 -*-
"""К-20: признак агрегата в порядке выдачи — двигатель против ВСУ.

Проверяем ровно то, что обещает карточка: при вопросе про двигатель листы
книг АИ-9В и SAFIR уходят ниже листов ТВ3-117; книги без признака (РТЭ
вертолёта) равноправны и не двигаются; вопрос без названного агрегата
порядок не меняет; старая база без колонки ``aggregate`` работает как
раньше. Состав выдачи, ``snippet`` и ``score`` не меняются.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest  # noqa: E402

from pdfgraph.answer import (  # noqa: E402
    build_answer,
    named_aggregates,
    prefer_aggregate_order,
    without_foreign_aggregate,
)
from pdfgraph.documents import fill_aggregates, fill_missing  # noqa: E402
from pdfgraph.query import Fragment  # noqa: E402
from pdfgraph.store import Store  # noqa: E402

TV3 = "Двигатель ТВ3-117 078.00.5700 РЭ1 книга_1 (изм. от 05.03.2026).pdf"
AI9 = ("Вспомогательной силовой установки РЭ и ТО АИ-9В (изм. 10 от "
       "31.05.2018).pdf")
SAFIR = ("Вспомогательной силовой установки SafirPG 05-01 (изм. 11 от "
         "13.12.2018).pdf")
PLANER = ("Руководство по технической эксплуатации РТЭ Ми-8МТВ-1 кн. 4 "
          "(изм. от 11.04.2025).pdf")

ENGINE_QUESTION = "порядок регулировки давления масла в системе смазки двигателя"
APU_QUESTION = "ВСУ АИ-9В не запускается"
PLAIN_QUESTION = "давление масла в системе смазки"

SNIPPET = "ПОРЯДОК РЕГУЛИРОВКИ ДАВЛЕНИЯ МАСЛА"


def make_store(tmp_path, documents) -> Store:
    """Store с листами-заглушками и заполненным признаком агрегата (К-19)."""
    store = Store(str(tmp_path / "graph.db"))
    for document in documents:
        store.upsert_page(document, 1, "Ми-8МТВ", "072.00.00", "", SNIPPET,
                          SNIPPET.lower())
    fill_missing(store)
    fill_aggregates(store)
    return store


def sheet(document: str, score: float = 0.9, page: int = 1) -> Fragment:
    """Фрагмент выдачи: документ, лист, дословный сниппет, оценка."""
    return Fragment(document=document, page=page, system_code="072.00.00",
                    subsystem_code="", snippet=SNIPPET, char_start=0,
                    char_end=len(SNIPPET), score=score, kind="body")


# --- Слова вопроса ----------------------------------------------------------


def test_named_aggregates_reads_engine_word_only():
    """«двигатель» без ВСУ — предпочитается ТВ3-117; остальное — пусто."""
    assert named_aggregates(ENGINE_QUESTION) == frozenset({"ТВ3-117"})
    assert named_aggregates(APU_QUESTION) == frozenset()
    assert named_aggregates("Safir не выходит на режим") == frozenset()


def test_named_aggregates_empty_when_both_or_none():
    """Названы оба агрегата или ни один — правило не включается."""
    assert named_aggregates("давление масла двигателя при запуске ВСУ") == frozenset()
    assert named_aggregates(PLAIN_QUESTION) == frozenset()
    assert named_aggregates("температура воздуха на входе в стартер для ВСУ SAFIR"
                            ) == frozenset()


# --- Перестановка -----------------------------------------------------------


def test_engine_question_moves_foreign_books_down(tmp_path):
    """Вопрос про двигатель: АИ-9В и SAFIR — в конце, РТЭ и ТВ3 — впереди."""
    store = make_store(tmp_path, [TV3, AI9, SAFIR, PLANER])
    try:
        fragments = [sheet(AI9), sheet(PLANER), sheet(SAFIR), sheet(TV3)]
        ordered = prefer_aggregate_order(store, ENGINE_QUESTION, fragments)
        assert [item.document for item in ordered] == [PLANER, TV3, AI9, SAFIR]
    finally:
        store.close()


def test_apu_question_keeps_order(tmp_path):
    """Вопрос про ВСУ порядок не меняет: параметр может быть в РЭ двигателя.

    Основание — запись golden p19: вопрос «…для ВСУ SAFIR», эталон — лист
    РЭ двигателя (п. 2.3.24 даёт нормы и для SAFIR, и для АИ-9В).
    """
    store = make_store(tmp_path, [TV3, AI9, SAFIR, PLANER])
    try:
        fragments = [sheet(TV3), sheet(AI9), sheet(PLANER)]
        ordered = prefer_aggregate_order(store, APU_QUESTION, fragments)
        assert ordered == fragments
    finally:
        store.close()


def test_plain_question_keeps_order(tmp_path):
    """Агрегат не назван — порядок выдачи прежний, байт-в-байт."""
    store = make_store(tmp_path, [TV3, AI9, SAFIR, PLANER])
    try:
        fragments = [sheet(AI9), sheet(PLANER), sheet(TV3)]
        ordered = prefer_aggregate_order(store, PLAIN_QUESTION, fragments)
        assert ordered == fragments
    finally:
        store.close()


def test_order_changes_only_order_not_content(tmp_path):
    """Состав, сниппеты и оценки не меняются — двигается только порядок."""
    store = make_store(tmp_path, [TV3, AI9, SAFIR, PLANER])
    try:
        fragments = [sheet(AI9, 0.91), sheet(PLANER, 0.90), sheet(SAFIR, 0.89),
                     sheet(TV3, 0.88)]
        ordered = prefer_aggregate_order(store, ENGINE_QUESTION, fragments)
        assert sorted(ordered, key=lambda item: item.document) == sorted(
            fragments, key=lambda item: item.document)
        assert [item.score for item in ordered] == [0.90, 0.88, 0.91, 0.89]
        assert {item.snippet for item in ordered} == {SNIPPET}
    finally:
        store.close()


def test_store_without_aggregate_column_keeps_order(tmp_path):
    """База до v9: колонки нет — порядок не меняется, ошибка в лог."""
    if sqlite3.sqlite_version_info < (3, 35, 0):
        pytest.skip("DROP COLUMN требует SQLite 3.35+")
    store = make_store(tmp_path, [TV3, AI9])
    try:
        store._connection.execute("ALTER TABLE documents DROP COLUMN aggregate")
        store._connection.commit()
        fragments = [sheet(AI9), sheet(TV3)]
        assert prefer_aggregate_order(store, ENGINE_QUESTION, fragments) == fragments
    finally:
        store.close()


# --- Отсечение цитат из чужого агрегата -------------------------------------


def test_foreign_sheets_dropped_when_own_present(tmp_path):
    """Есть свой лист или РТЭ — листы АИ-9В/SAFIR в ответ не попадают."""
    store = make_store(tmp_path, [TV3, AI9, SAFIR, PLANER])
    try:
        fragments = [sheet(AI9), sheet(PLANER), sheet(SAFIR), sheet(TV3)]
        kept = without_foreign_aggregate(store, ENGINE_QUESTION, fragments)
        assert [item.document for item in kept] == [PLANER, TV3]
    finally:
        store.close()


def test_foreign_sheets_kept_when_nothing_else(tmp_path):
    """Кроме чужого агрегата ничего нет — выдача не обнуляется."""
    store = make_store(tmp_path, [TV3, AI9, SAFIR])
    try:
        fragments = [sheet(AI9), sheet(SAFIR)]
        kept = without_foreign_aggregate(store, ENGINE_QUESTION, fragments)
        assert kept == fragments
    finally:
        store.close()


def test_plain_question_keeps_everything_even_foreign(tmp_path):
    """Агрегат не назван — отсечения нет, даже если в выдаче две ВСУ."""
    store = make_store(tmp_path, [TV3, AI9, SAFIR])
    try:
        fragments = [sheet(AI9), sheet(SAFIR), sheet(TV3)]
        kept = without_foreign_aggregate(store, PLAIN_QUESTION, fragments)
        assert kept == fragments
    finally:
        store.close()


# --- Ответ целиком ----------------------------------------------------------


def test_engine_answer_does_not_cite_apu_book(tmp_path, monkeypatch):
    """Вопрос про двигатель: первым идёт лист ТВ3-117, АИ-9В не цитируется.

    Поиск подменён (как в tests/test_answer.py): канал отдаёт первым лист
    АИ-9В — ровно тот случай, что владелец увидел в живой программе.
    """
    import pdfgraph.answer as answer_module

    store = make_store(tmp_path, [TV3, AI9])
    try:
        fragments = [sheet(AI9, 0.95), sheet(TV3, 0.94)]
        monkeypatch.setattr(answer_module, "search",
                            lambda *_args, **_kwargs: list(fragments))
        answer = build_answer(store, ENGINE_QUESTION, "Ми-8МТВ",
                              search_mode="lexical")
        assert not answer.refusal
        assert answer.fragments[0].document == TV3
        cited = {answer.fragments[index].document
                 for claim in answer.claims for index in claim.evidence}
        assert cited == {TV3}
        for claim in answer.claims:
            for index in claim.evidence:
                assert claim.text in answer.fragments[index].snippet
    finally:
        store.close()

