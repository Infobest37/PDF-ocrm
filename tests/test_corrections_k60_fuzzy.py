# -*- coding: utf-8 -*-
"""К-60: память исправлений — нечёткое совпадение вопроса.

Живой тест 29.11.2026: память К-59 ловит только «слово в слово» —
«наемный источник» (опечатка) и «наземный источник питания не
подключается» (перестановка слов) её обходят. Нечёткое совпадение —
по набору содержательных слов поверх normalize_for_search (вариант A,
решение владельца 30.11.2026).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from conftest import FX_DOCUMENT, FX_TEXT_12, populate  # noqa: E402
from pdfgraph.answer import Answer, Claim  # noqa: E402
from pdfgraph.query import Fragment  # noqa: E402
from pdfgraph.store import Store  # noqa: E402
from pdfgraph.verify import all_verified, verify_citations  # noqa: E402
from pdfgraph.corrections import (Correction, apply_memory,  # noqa: E402
                                  find_correction, load_corrections)

#: Живая запись журнала от 29.11.2026 (feedback.jsonl).
LIVE_QUESTION = "Что делать если не подключается наземный источник питания?"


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


def make_answer() -> Answer:
    text = "текст листа сорок семь"
    fragment = Fragment(document=FX_DOCUMENT, page=47,
                        system_code="023.00.00", subsystem_code="",
                        snippet=text, char_start=0, char_end=len(text),
                        score=1.0, kind="text")
    return Answer(question="вопрос", claims=[Claim(text=text, evidence=[0])],
                  fragments=[fragment])


def live_correction(page: int = 12) -> dict[str, Correction]:
    return {"нечто": Correction(question=LIVE_QUESTION,
                                document=FX_DOCUMENT, page=page)}


# --- поиск записи (find_correction) -------------------------------------------


def test_find_exact_match_still_works():
    corrections = live_correction()
    found = find_correction(corrections, LIVE_QUESTION)
    assert found is not None and found.page == 12


def test_find_word_reorder():
    """Перестановка слов из живого теста 29.11 — память ловит."""
    found = find_correction(
        live_correction(), "Наземный источник питания не подключается")
    assert found is not None and found.page == 12


def test_find_single_typo():
    """Опечатка в одну букву («наемный») из живого теста 29.11."""
    found = find_correction(
        live_correction(),
        "Что делать если не подключается наемный источник питания?")
    assert found is not None and found.page == 12


def test_find_wordform_common_stem():
    """Словоформа с другим суффиксом («подключился») — общая основа."""
    found = find_correction(
        live_correction(),
        "Что делать если не подключился наземный источник питания?")
    assert found is not None and found.page == 12


def test_find_short_word_wordform():
    """Короткое слово-словоформа: «баки» ловит «бак» (префикс)."""
    corrections = {"к": Correction(question="Что входит в расходный бак?",
                                   document=FX_DOCUMENT, page=12)}
    found = find_correction(corrections, "Что входит в расходные баки?")
    assert found is not None and found.page == 12


def test_find_extra_words_ok():
    """Лишнее слово вопроса не мешает, если покрытие в норме."""
    found = find_correction(
        live_correction(),
        "Не подключается наземный источник питания вертолета")
    assert found is not None and found.page == 12


def test_no_match_different_topic():
    """Чужой вопрос («не работает генератор») память не ловит."""
    assert find_correction(live_correction(),
                           "Что делать если не работает генератор?") is None


def test_no_match_stopwords_only():
    """Вопрос из одних служебных слов не ловится и не падает."""
    assert find_correction(live_correction(), "что делать если") is None


def test_no_match_negation_flipped():
    """«не» меняет смысл: вопрос без «не» к записи с «не» не подходит."""
    found = find_correction(
        live_correction(),
        "Что делать если подключается наземный источник питания?")
    assert found is None


def test_no_match_two_typos():
    """Две опечатки в решающем слове — не ловим (чистый вариант A)."""
    corrections = {"к": Correction(question="Наземный источник питания",
                                   document=FX_DOCUMENT, page=12)}
    assert find_correction(corrections,
                           "Наизмный источник питания") is None


def test_no_match_short_word_typo():
    """Опечатка в коротком слове («баг» вместо «бак») не ловится."""
    corrections = {"к": Correction(question="Что входит в расходный бак?",
                                   document=FX_DOCUMENT, page=12)}
    assert find_correction(corrections,
                           "Что входит в расходный баг?") is None


def test_find_best_coverage_wins():
    """Из двух подходящих записей берётся та, что покрыта лучше."""
    corrections = {
        "а": Correction(question="не подключается источник питания",
                        document=FX_DOCUMENT, page=47),
        "б": Correction(question=LIVE_QUESTION,
                        document=FX_DOCUMENT, page=12),
    }
    found = find_correction(
        corrections, "источник питания не подключается наземный")
    assert found is not None and found.page == 12


def test_find_tie_latest_wins():
    """Равное покрытие двух записей — побеждает поздняя (как в К-59)."""
    corrections = {
        "а": Correction(question="наземный источник питания вертолета",
                        document=FX_DOCUMENT, page=47),
        "б": Correction(question="бортовой источник питания вертолета",
                        document=FX_DOCUMENT, page=12),
    }
    found = find_correction(corrections, "источник питания вертолета")
    assert found is not None and found.page == 12


# --- подъём листа через apply_memory -------------------------------------------


def test_memory_lifts_sheet_on_reorder(tmp_path):
    store, db_path = make_store(tmp_path)
    try:
        write_feedback(db_path, [{
            "question": LIVE_QUESTION,
            "correct_sheet": f"{FX_DOCUMENT} л. 12"}])
        lifted = apply_memory(
            store, db_path,
            "наземный источник питания не подключается", make_answer())
        assert lifted.fragments[0].page == 12
        assert FX_TEXT_12 in lifted.claims[0].text
        assert all_verified(verify_citations(lifted, store))
    finally:
        store.close()


def test_memory_lifts_sheet_on_typo(tmp_path):
    store, db_path = make_store(tmp_path)
    try:
        write_feedback(db_path, [{
            "question": LIVE_QUESTION,
            "correct_sheet": f"{FX_DOCUMENT} л. 12"}])
        lifted = apply_memory(
            store, db_path,
            "Что делать если не подключается наемный источник питания?",
            make_answer())
        assert lifted.fragments[0].page == 12
        assert all_verified(verify_citations(lifted, store))
    finally:
        store.close()


def test_memory_noop_on_different_topic(tmp_path):
    store, db_path = make_store(tmp_path)
    try:
        write_feedback(db_path, [{
            "question": LIVE_QUESTION,
            "correct_sheet": f"{FX_DOCUMENT} л. 12"}])
        answer = make_answer()
        lifted = apply_memory(store, db_path, "не работает генератор", answer)
        assert lifted is answer
    finally:
        store.close()


def test_memory_journal_loaded_once_still_last_wins(tmp_path):
    """Точное совпадение по-прежнему берёт последнюю запись журнала."""
    store, db_path = make_store(tmp_path)
    try:
        write_feedback(db_path, [
            {"question": "вопрос", "correct_sheet": f"{FX_DOCUMENT} л. 47"},
            {"question": "вопрос", "correct_sheet": f"{FX_DOCUMENT} л. 12"},
        ])
        corrections = load_corrections(db_path)
        found = find_correction(corrections, "вопрос")
        assert found is not None and found.page == 12
    finally:
        store.close()
