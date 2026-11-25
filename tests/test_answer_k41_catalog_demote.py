# -*- coding: utf-8 -*-
"""К-41: лист с формулой назначения поднимается на интенте «назначение».

Решение владельца 25.11.2026 (условие 1): правило решает по ТЕКСТУ листа,
а не по ``page_kind``. На вопросе с интентом «назначение» лист, где рядом
с объектом вопроса стоит формула назначения («предназначен для», «служит
для», «используется для»; тиры глаголов — Г2в из ``humanize.py``),
получает приоритет над листами без такой формулы, в том числе над
``table``. Формулы нет ни у одного листа — порядок прежний. Состав
выдачи, ``snippet`` и ``score`` не меняются.

Тесты 1–2 написаны до правки и падают на ней.
"""

from __future__ import annotations

from pdfgraph.answer import prefer_purpose_order
from pdfgraph.query import Fragment
from pdfgraph.store import Store
from pdfprepare.normalize import normalize_for_search

CATALOG = "Двигатель ТВ3-117 Каталог КДЭ.pdf"
MANUAL = "Двигатель ТВ3-117 РЭ1 книга_2.pdf"
QUESTION = "Для чего нужен исполнительный механизм ИМ-3А"

#: Лист назначения: формула рядом с объектом («ИМ-ЗА … предназначен для»),
#: OCR печатает обозначение кириллической «З», как на л.268 базы.
TEXT_PURPOSE = ("Исполнительный механизм ИМ-ЗА (см. 072-00-00) "
                "предназначен для перепуска топлива в системе автоматики.")
TEXT_TABLE = ("Наименование Исполнительный механизм 072-00-00 ИМ-3А "
              "Количество 1 Примечание")
TEXT_OTHER = "Общие сведения об установке и техническом обслуживании."
TEXT_CONTENTS = "Содержание. Исполнительный механизм ИМ-3А ..... 244"


def _store(tmp_path, rows: list[tuple[str, int, str, str]]) -> Store:
    """Store с листами ``(document, page, text, page_kind)``."""
    store = Store(str(tmp_path / "graph.db"))
    for document, page, text, kind in rows:
        store.upsert_page(document, page, "Ми-8МТВ", "072.00.00", "", text,
                          normalize_for_search(text))
        if kind:
            store.set_page_kind(document, page, kind)
    return store


def _fragment(store: Store, document: str, page: int,
              score: float = 0.9) -> Fragment:
    text = store.page_text(document, page)
    return Fragment(
        document=document, page=page, system_code="072.00.00",
        subsystem_code="", snippet=text, char_start=0, char_end=len(text),
        score=score, kind="semantic",
    )


def _pairs(fragments: list[Fragment]) -> list[tuple[str, int]]:
    return [(fragment.document, fragment.page) for fragment in fragments]


def _order(tmp_path, rows, pages, question=QUESTION, scores=None):
    store = _store(tmp_path, rows)
    scores = scores or {}
    fragments = [_fragment(store, doc, page, scores.get((doc, page), 0.9))
                 for doc, page in pages]
    ordered = prefer_purpose_order(store, question, fragments)
    return fragments, ordered


# --- 1. Красный тест: лист назначения поднимается (реальные метки базы) -----


def test_purpose_sheet_raised_over_catalog_pages(tmp_path):
    """244 table, 330 other, 242 contents, 268 purpose — ровно так в базе."""
    rows = [
        (CATALOG, 244, TEXT_TABLE, "table"),
        (CATALOG, 330, TEXT_OTHER, "other"),
        (CATALOG, 242, TEXT_CONTENTS, "contents"),
        (MANUAL, 268, TEXT_PURPOSE, "purpose"),
    ]
    pages = [(CATALOG, 244), (CATALOG, 330), (CATALOG, 242), (MANUAL, 268)]
    scores = {(CATALOG, 244): 0.9986, (CATALOG, 330): 0.9987,
              (CATALOG, 242): 0.9986, (MANUAL, 268): 0.9986}

    fragments, ordered = _order(tmp_path, rows, pages, scores=scores)

    assert _pairs(ordered)[0] == (MANUAL, 268)
    # Состав выдачи и score прежние — двигался только порядок.
    assert set(map(id, ordered)) == set(map(id, fragments))
    assert [f.score for f in ordered] == [0.9986, 0.9986, 0.9987, 0.9986]


# --- 2. Вопрос без интента «назначение» — порядок байт-в-байт -------------


def test_other_intent_keeps_order(tmp_path):
    rows = [
        (CATALOG, 244, TEXT_TABLE, "table"),
        (MANUAL, 268, TEXT_PURPOSE, "purpose"),
    ]
    pages = [(CATALOG, 244), (MANUAL, 268)]

    _fragments, ordered = _order(
        tmp_path, rows, pages, question="Какое давление масла в редукторе")

    assert _pairs(ordered) == pages


# --- 3. Формула уже у лидера — порядок не меняется ------------------------


def test_leader_with_formula_keeps_order(tmp_path):
    rows = [
        (MANUAL, 268, TEXT_PURPOSE, "purpose"),
        (CATALOG, 244, TEXT_TABLE, "table"),
    ]
    pages = [(MANUAL, 268), (CATALOG, 244)]

    _fragments, ordered = _order(tmp_path, rows, pages)

    assert _pairs(ordered) == pages


# --- 4. Формулы нет ни у кого — порядок прежний ---------------------------


def test_no_formula_anywhere_keeps_order(tmp_path):
    rows = [
        (CATALOG, 244, TEXT_TABLE, "table"),
        (CATALOG, 330, TEXT_OTHER, "other"),
    ]
    pages = [(CATALOG, 244), (CATALOG, 330)]

    _fragments, ordered = _order(tmp_path, rows, pages)

    assert _pairs(ordered) == pages


# --- 6. Обозначения нет ни на одном листе — подъём по формуле и объекту ----


def test_purpose_raised_by_object_when_no_designator(tmp_path):
    """Хомут: обозначения в вопросе нет, поднимает формула рядом с объектом."""
    rows = [
        (CATALOG, 633, "Каталог деталей. Хомут соединительный 8АТ.7714.150",
         "catalog"),
        (MANUAL, 113, "Крепление патрубка осуществляется с помощью хомута. "
                      "Хомут предназначен для стягивания фланцев.", "purpose"),
    ]
    pages = [(CATALOG, 633), (MANUAL, 113)]

    _fragments, ordered = _order(
        tmp_path, rows, pages, question="Для чего нужен соединительный хомут")

    assert _pairs(ordered) == [(MANUAL, 113), (CATALOG, 633)]


def test_formula_without_question_object_is_not_enough(tmp_path):
    rows = [
        (CATALOG, 244, TEXT_TABLE, "table"),
        (CATALOG, 330, "Насос предназначен для подачи топлива.", "other"),
    ]
    pages = [(CATALOG, 244), (CATALOG, 330)]

    _fragments, ordered = _order(tmp_path, rows, pages)

    assert _pairs(ordered) == pages
