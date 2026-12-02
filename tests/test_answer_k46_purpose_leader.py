# -*- coding: utf-8 -*-
"""К-46: лидер вопроса назначения — лист с формулой объекта, даже если
его нет в выдаче.

Обозначение в вопросе есть, а листа с формулой в выдаче нет (К-62:
РТЭ кн. 7 л. 16 для ИН-4 — лексика ранг 14, вектор глубже топ-50) —
лист назначения ищется по корпусу и поднимается лидером. Формулы у
объекта нет нигде — честная пометка, а не молчаливый чужой лист.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pdfgraph.answer import (prefer_purpose_order,  # noqa: E402
                             purpose_sheet_by_designator,
                             _purpose_window_formula)
from pdfgraph.query import Fragment  # noqa: E402
from pdfgraph.store import Store  # noqa: E402
from pdfprepare.normalize import normalize_for_search  # noqa: E402

QUESTION = "для чего нужен ИН-4"
DESIGNATOR = "ИН-4"

#: Лист назначения (эталон К-62 — РТЭ кн. 7 л. 16): состав-формула.
PURPOSE_TEXT = (
    "РУКОВОДСТВО ПО ТЕХНИЧЕСКОЙ ЭКСПЛУАТАЦИИ\n"
    "АВТОПИЛОТ АП-34Б — ОПИСАНИЕ И РАБОТА\n"
    "В комплект автопилота АП-34Б входят: вычислитель В-45, "
    "индикатор нулевой ИН-4, усилитель УМ-11. "
    "Индикатор нулевой ИН-4 установлен на центральном пульте экипажа.\n"
)
#: Лист-техкарта: обозначение есть, формулы у объекта нет.
TECHCARD_TEXT = (
    "ТЕХНОЛОГИЧЕСКАЯ КАРТА\n"
    "Проверка автопилота АП-34Б. Подвижные индексы К и Т на индикаторе "
    "ИН-4 должны быть в среднем положении (приблизительно ± толщина "
    "индекса). Должна загореться лампочка ВКЛ. КРЕН-ТАНГАЖ.\n"
)

DOC_PURPOSE = "РТЭ кн.7.pdf"
DOC_TECHCARD = "Д-1263 ч.2.pdf"


def make_store(tmp_path) -> Store:
    store = Store(str(tmp_path / "graph.db"))
    store.upsert_page(DOC_TECHCARD, 17, "Ми-8МТВ", "022.00.00", "022.10.00",
                      TECHCARD_TEXT, normalize_for_search(TECHCARD_TEXT))
    store.upsert_page(DOC_PURPOSE, 16, "Ми-8МТВ", "022.00.00", "022.10.00",
                      PURPOSE_TEXT, normalize_for_search(PURPOSE_TEXT))
    store._connection.execute(
        "UPDATE pages SET page_kind=? WHERE document=? AND page=?",
        ("techcard", DOC_TECHCARD, 17))
    store._connection.execute(
        "UPDATE pages SET page_kind=? WHERE document=? AND page=?",
        ("purpose", DOC_PURPOSE, 16))
    store._connection.commit()
    return store


def make_fragment(document: str, page: int, text: str) -> Fragment:
    return Fragment(document=document, page=page, system_code="022.00.00",
                    subsystem_code="022.10.00", snippet=text[:300],
                    char_start=0, char_end=300, score=1.0, kind="text")


def test_window_formula_subject():
    """Формула в окне обозначения: состав есть, процедурный текст — нет."""
    assert _purpose_window_formula(
        normalize_for_search(PURPOSE_TEXT), DESIGNATOR) is True
    assert _purpose_window_formula(
        normalize_for_search(TECHCARD_TEXT), DESIGNATOR) is False


def test_corpus_sheet_found(tmp_path):
    """Лист назначения находится по корпусу, хоть его нет в выдаче."""
    store = make_store(tmp_path)
    try:
        sheet = purpose_sheet_by_designator(store, QUESTION, DESIGNATOR, 1.0)
        assert sheet is not None
        assert sheet.document == DOC_PURPOSE and sheet.page == 16
        assert "ИН-4" in sheet.snippet
    finally:
        store.close()


def test_corpus_sheet_promoted(tmp_path):
    """Лидером становится корпусный лист назначения, не техкарта."""
    store = make_store(tmp_path)
    try:
        fragments = [make_fragment(DOC_TECHCARD, 17, TECHCARD_TEXT)]
        ordered = prefer_purpose_order(store, QUESTION, fragments)
        assert str(ordered[0].document) == DOC_PURPOSE
        assert int(ordered[0].page) == 16
    finally:
        store.close()


def test_no_formula_no_lift(tmp_path):
    """Формулы у объекта нет в корпусе — порядок выдачи прежний."""
    store = Store(str(tmp_path / "graph.db"))
    store.upsert_page(DOC_TECHCARD, 17, "Ми-8МТВ", "022.00.00", "022.10.00",
                      TECHCARD_TEXT, normalize_for_search(TECHCARD_TEXT))
    store._connection.commit()
    try:
        fragments = [make_fragment(DOC_TECHCARD, 17, TECHCARD_TEXT)]
        assert purpose_sheet_by_designator(
            store, QUESTION, DESIGNATOR, 1.0) is None
        ordered = prefer_purpose_order(store, QUESTION, fragments)
        assert [int(f.page) for f in ordered] == [17]
    finally:
        store.close()


def test_other_intent_untouched(tmp_path):
    """Не вопрос назначения — правило молчит, порядок прежний."""
    store = make_store(tmp_path)
    try:
        fragments = [make_fragment(DOC_TECHCARD, 17, TECHCARD_TEXT)]
        ordered = prefer_purpose_order(
            store, "как проверить ИН-4", fragments)
        assert [int(f.page) for f in ordered] == [17]
    finally:
        store.close()
