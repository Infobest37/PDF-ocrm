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
    engine_books,
    engine_choice,
    filter_by_engine,
    named_aggregates,
    named_engine,
    prefer_aggregate_order,
    prefer_work_title,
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
    К-21: книга двигателя приходит параметром ``engine`` (шаг выбора книги
    стоит до ответа, поэтому без параметра ответа здесь уже нет), а в
    поисковый запрос подставляется её имя — поэтому листы называют
    двигатель, как настоящие листы РЭ.
    """
    import pdfgraph.answer as answer_module

    store = make_store(tmp_path, [TV3, AI9])
    try:
        for document, name in ((TV3, "ТВ3-117"), (AI9, "АИ-9В")):
            text = f"{name} {SNIPPET}"
            store.upsert_page(document, 2, "Ми-8МТВ", "072.00.00", "", text,
                              text.lower())
        fragments = [sheet(AI9, 0.95, page=2), sheet(TV3, 0.94, page=2)]
        monkeypatch.setattr(answer_module, "search",
                            lambda *_args, **_kwargs: list(fragments))
        answer = build_answer(store, ENGINE_QUESTION, "Ми-8МТВ",
                              search_mode="lexical", engine="ТВ3-117")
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

# --- К-21: шаг выбора книги двигателя ---------------------------------------


def test_engine_books_lists_only_books_present_in_db(tmp_path):
    """Шаг выбора предлагает только книги, которые есть в базе."""
    store = make_store(tmp_path, [TV3, AI9])
    try:
        assert engine_books(store) == ["ТВ3-117", "АИ-9В"]
    finally:
        store.close()
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    plain = make_store(plain_dir, [PLANER])
    try:
        assert engine_books(plain) == []
    finally:
        plain.close()


def test_engine_choice_text_and_options_are_pinned(tmp_path):
    """Текст шага и варианты заморожены; цитат и листов у вариантов нет."""
    store = make_store(tmp_path, [TV3, AI9, SAFIR])
    try:
        choice = engine_choice(store, ENGINE_QUESTION)
        assert choice["decision"] == "ask_engine"
        assert choice["question"] == (
            "Уточните двигатель: ТВ3-117 / АИ-9В / SAFIR")
        assert [option["label"] for option in choice["options"]] == [
            "ТВ3-117", "АИ-9В", "SAFIR"]
        assert [option["id"] for option in choice["options"]] == ["1", "2", "3"]
        for option in choice["options"]:
            assert option["engine"] == option["label"]
            assert option["fragment_ids"] == []
    finally:
        store.close()


def test_engine_choice_skipped_when_engine_named(tmp_path):
    """Имя двигателя в вопросе отменяет шаг выбора книги."""
    store = make_store(tmp_path, [TV3, AI9, SAFIR])
    try:
        for named in ("ТВ3-117", "тв3", "ТВ-3", "АИ-9В", "Safir", "сафир"):
            assert engine_choice(store, f"{ENGINE_QUESTION} {named}") is None, named
    finally:
        store.close()


def test_engine_choice_needs_engine_word_and_procedure_intent(tmp_path):
    """Без слова «двигатель», без интента-процедуры и на одной книге шага нет."""
    store = make_store(tmp_path, [TV3, AI9, SAFIR])
    try:
        assert engine_choice(store, PLAIN_QUESTION) is None
        assert engine_choice(store, APU_QUESTION) is None
        assert engine_choice(
            store, "какое давление масла должно быть в двигателе") is None
    finally:
        store.close()
    single_dir = tmp_path / "single"
    single_dir.mkdir()
    single = make_store(single_dir, [TV3])
    try:
        assert engine_choice(single, ENGINE_QUESTION) is None
    finally:
        single.close()


def test_named_engine_reads_words_only():
    """Имя книги читается теми же словами, что отменяют шаг выбора."""
    assert named_engine("двигатель ТВ3-117 не запускается") == "ТВ3-117"
    assert named_engine("тв-3 греется") == "ТВ3-117"
    assert named_engine("АИ-9 не запускается") == "АИ-9В"
    assert named_engine("Safir PG 05-01") == "SAFIR"
    assert named_engine(ENGINE_QUESTION) is None


def test_filter_by_engine_keeps_chosen_and_plain_books(tmp_path):
    """Фильтр книги оставляет её листы и книги без признака агрегата."""
    store = make_store(tmp_path, [TV3, AI9, SAFIR, PLANER])
    try:
        fragments = [sheet(AI9, 0.99), sheet(PLANER, 0.98),
                     sheet(TV3, 0.97), sheet(SAFIR, 0.96)]
        kept = filter_by_engine(store, "ТВ3-117", fragments)
        assert [item.document for item in kept] == [PLANER, TV3]
        assert [item.score for item in kept] == [0.98, 0.97]
        assert filter_by_engine(store, "АИ-9В", fragments) == [
            fragments[0], fragments[1]]
    finally:
        store.close()


def _work_title_store(tmp_path, title: str) -> Store:
    """Store с листом-техкартой ТВ3 (поле «Наименование работы»)."""
    store = make_store(tmp_path, [TV3])
    text = f"ТЕХКАРТА\nНаименование работы: {title}"
    store.upsert_page(TV3, 5, "Ми-8МТВ", "072.00.00", "", text, text.lower())
    store.set_page_kind(TV3, 5, "techcard")
    return store


def test_prefer_work_title_promotes_matching_techcard(tmp_path):
    """Лист-техкарта с названием работы вопроса идёт первым, состав прежний."""
    store = _work_title_store(
        tmp_path, "Регулировка давления масла в системе смазки")
    try:
        fragments = [sheet(TV3, 0.95, page=1), sheet(TV3, 0.90, page=5)]
        promoted = prefer_work_title(store, ENGINE_QUESTION, fragments)
        assert [item.page for item in promoted] == [5, 1]
        assert promoted[1] == fragments[0]
        assert fragments[0].page == 1  # исходный список не переставлен
    finally:
        store.close()


def test_prefer_work_title_needs_two_shared_stems(tmp_path):
    """Одна общая основа — не повод переставлять выдачу."""
    store = _work_title_store(tmp_path, "Регулировка зазоров")
    try:
        fragments = [sheet(TV3, 0.95, page=1), sheet(TV3, 0.90, page=5)]
        assert prefer_work_title(store, ENGINE_QUESTION, fragments) == fragments
    finally:
        store.close()


def test_build_answer_returns_ask_engine_before_answer(tmp_path, monkeypatch):
    """Процедура про двигатель без имени книги — исход ask_engine, не отказ.

    Поиск подменён: до вопроса о книге дело доходит даже с готовой выдачей.
    """
    import pdfgraph.answer as answer_module

    store = make_store(tmp_path, [TV3, AI9, SAFIR])
    try:
        monkeypatch.setattr(answer_module, "search",
                            lambda *_args, **_kwargs: [sheet(TV3)])
        answer = build_answer(store, ENGINE_QUESTION, "Ми-8МТВ",
                              search_mode="lexical")
        assert answer.engine_choice is not None
        assert answer.engine_choice["decision"] == "ask_engine"
        assert answer.refusal is False
        assert answer.claims == []
        assert answer.fragments == []
    finally:
        store.close()


def test_build_answer_with_engine_drops_other_engine_books(tmp_path,
                                                          monkeypatch):
    """Выбранная книга сужает выдачу: листов АИ-9В и SAFIR в ней нет."""
    import pdfgraph.answer as answer_module

    store = make_store(tmp_path, [TV3, AI9, SAFIR])
    try:
        fragments = [sheet(AI9, 0.95), sheet(SAFIR, 0.94), sheet(TV3, 0.93)]
        monkeypatch.setattr(answer_module, "search",
                            lambda *_args, **_kwargs: list(fragments))
        answer = build_answer(store, ENGINE_QUESTION, "Ми-8МТВ",
                              search_mode="lexical", engine="ТВ3-117")
        assert answer.engine_choice is None
        assert [item.document for item in answer.fragments] == [TV3]
    finally:
        store.close()


def test_build_answer_engine_does_not_leave_without_fragments(tmp_path,
                                                              monkeypatch):
    """Если своей книги в выдаче нет, фильтр не оставляет пустоту."""
    import pdfgraph.answer as answer_module

    store = make_store(tmp_path, [TV3, AI9])
    try:
        monkeypatch.setattr(answer_module, "search",
                            lambda *_args, **_kwargs: [sheet(AI9)])
        answer = build_answer(store, ENGINE_QUESTION, "Ми-8МТВ",
                              search_mode="lexical", engine="ТВ3-117")
        assert [item.document for item in answer.fragments] == [AI9]
    finally:
        store.close()


# --- К-21: книга в тексте поискового запроса (решение владельца 20.11.2026) ---


def test_engine_choice_puts_chosen_book_first(tmp_path, monkeypatch):
    """К-21: листы выбранной книги идут первыми, даже если поиск дал их ниже.

    Состав выдачи не меняется (книги без признака остаются подтверждением:
    информация про двигатель бывает и в РТЭ), меняется только порядок —
    первая цитата берётся из книги, которую выбрал инженер.
    """
    import pdfgraph.answer as answer_module

    store = make_store(tmp_path, [PLANER, SAFIR, TV3])
    try:
        fragments = [sheet(PLANER, 0.99), sheet(TV3, 0.98), sheet(SAFIR, 0.97)]
        monkeypatch.setattr(answer_module, "search",
                            lambda *_args, **_kwargs: list(fragments))
        answer = build_answer(store, ENGINE_QUESTION, "Ми-8МТВ",
                              search_mode="lexical", engine="SAFIR")
        assert answer.fragments[0].document == SAFIR
        assert answer.fragments[0].score == 0.97
        assert answer.claims[0].evidence[0] == 0
        assert {answer.fragments[index].document
                for claim in answer.claims for index in claim.evidence} == {
                    SAFIR, PLANER}
    finally:
        store.close()


def test_engine_param_composes_search_query(tmp_path, monkeypatch):
    """Выбранная книга подставляется в текст поискового запроса.

    Владелец 20.11.2026: программа «собирает вопрос до кучи» — вопрос
    «как проверить давление масла в двигателе?» с выбранной книгой SAFIR
    ищется как «как проверить давление масла в двигателе SAFIR?». Вопрос
    ответа, цитаты и машинная проверка остаются прежними.
    """
    import pdfgraph.answer as answer_module

    store = make_store(tmp_path, [TV3, AI9, SAFIR])
    seen: list[str] = []

    def fake_search(_store, question, *_args, **_kwargs):
        seen.append(question)
        return [sheet(SAFIR)]

    try:
        monkeypatch.setattr(answer_module, "search", fake_search)
        answer = build_answer(
            store, "как проверить давление масла в двигателе?", "Ми-8МТВ",
            search_mode="lexical", engine="SAFIR")
        assert seen == ["как проверить давление масла в двигателе SAFIR?"]
        assert answer.question == "как проверить давление масла в двигателе?"
    finally:
        store.close()


def test_engine_param_appends_name_without_question_mark(tmp_path, monkeypatch):
    """Вопрос без «?» получает имя книги в конце — ровно один раз."""
    import pdfgraph.answer as answer_module

    store = make_store(tmp_path, [TV3])
    seen: list[str] = []

    def fake_search(_store, question, *_args, **_kwargs):
        seen.append(question)
        return [sheet(TV3)]

    try:
        monkeypatch.setattr(answer_module, "search", fake_search)
        build_answer(store, ENGINE_QUESTION, "Ми-8МТВ", search_mode="lexical",
                     engine="ТВ3-117")
        assert seen == [f"{ENGINE_QUESTION} ТВ3-117"]
    finally:
        store.close()
