# -*- coding: utf-8 -*-
"""К-68: номер карты есть в нескольких книгах — показать варианты.

Голый номер («тех карта 202») не говорит, из какой книги карта: одна и та
же нумерация живёт и в РЭ двигателя, и в РТЭ вертолёта, и в РТЭ
генераторов. Раньше такой запрос уходил в обычный поиск и отдавал текст
чужой карты; теперь собираются варианты по книгам (одна строка на книгу:
наименование + первый лист), а близкий номер (другая карта, цифры
отличаются) помечается отдельно и ответ в счёт не идёт.

Поиск, гейты отказа, verify, Claim.text и pages.text не затронуты.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pdfgraph.query import search  # noqa: E402
from pdfgraph.store import Store  # noqa: E402
from pdfgraph.techcard_card import (  # noqa: E402
    card_variants,
    collect_techcard_variants,
    similar_card_variants,
    techcard_variant_rows,
)
from pdfprepare.normalize import normalize_for_search  # noqa: E402

_ENGINE_A = "Двигатель ТВ3-117 078.00.5700 РЭ1 книга_1 (изм. от 05.03.2026).pdf"
_ENGINE_B = "Двигатель ТВ3-117 078.00.5700 РЭ1 книга_2 (изм. от 17.09.2024).pdf"
_GEN = "Генераторы ГТ40ПЧ8Б  ГТ40ПЧ8В  РТЭ (изм. 10 от 29.02.2012)_OCR.pdf"
_REGLAMENT = ("Регламент технического обслуживания Часть 2 Ми-8МТВ-1 А и РЭО "
              "(изм. 57 от 15.12.2023).pdf")

#: Лист карты № 202 в книге_1 двигателя.
_CARD_202_A = (
    "ТЕХНОЛОГИЧЕСКАЯ КАРТА № 202\n"
    "Наименование работы: Демонтаж и монтаж коллектора термопар\n"
    "072.00.00")
#: Лист карты № 202 в книге_2 двигателя — другая карта с тем же номером.
_CARD_202_B = (
    "ТЕХНОЛОГИЧЕСКАЯ КАРТА № 202\n"
    "Наименование работы: Консервация топливной системы\n"
    "072.00.00")
#: Лист 39 генераторов — карта № 204 («Внешний осмотр»).
_CARD_204_GEN = (
    "ТЕХНОЛОГИЧЕСКАЯ КАРТА № 204\n"
    "Наименование работы: ВНЕШНИЙ ОСМОТР\n024.21.00")
#: Лист карты № 202 в регламенте — строка регламента, когда карта там есть.
_CARD_202_REG = ("РЕГЛАМЕНТ ТЕХНИЧЕСКОГО ОБСЛУЖИВАНИЯ\n"
                 "ТЕХНОЛОГИЧЕСКАЯ КАРТА № 202\n"
                 "Наименование работы: Консервация топливной системы\n"
                 "072.00.00")


def _store(tmp_path, reglament: bool = False) -> Store:
    store = Store(str(tmp_path / "k68.db"))
    pages = [
        (_ENGINE_A, 381, _CARD_202_A),
        (_ENGINE_A, 410, _CARD_202_A),
        (_ENGINE_B, 34, _CARD_202_B),
        (_GEN, 39, _CARD_204_GEN),
    ]
    if reglament:
        pages.append((_REGLAMENT, 88, _CARD_202_REG))
    for document, page, text in pages:
        store.upsert_page(document, page, "Ми-8МТВ", "", "", text,
                          normalize_for_search(text))
    return store


def test_one_row_per_book(tmp_path):
    """Одна строка на книгу: книга_1 — два листа, но строка одна (первый)."""
    store = _store(tmp_path)
    try:
        variants = card_variants(store, "202")
        documents = [variant.document for variant in variants]
        assert documents == [_ENGINE_A, _ENGINE_B]
        assert variants[0].page == 381
        assert variants[0].title == "Демонтаж и монтаж коллектора термопар"
        assert variants[1].title == "Консервация топливной системы"
    finally:
        store.close()


def test_reglament_row_only_when_card_is_there(tmp_path):
    """Регламент — строка есть, если карта там есть; иначе строки нет."""
    store = _store(tmp_path)
    try:
        assert all(variant.document != _REGLAMENT
                   for variant in card_variants(store, "202"))
    finally:
        store.close()
    store = _store(tmp_path, reglament=True)
    try:
        rows = [variant for variant in card_variants(store, "202")
                if variant.document == _REGLAMENT]
        assert len(rows) == 1
        assert rows[0].page == 88
    finally:
        store.close()


def test_search_returns_techcard_fragments_for_bare_number(tmp_path):
    """«тех карта 202» — фрагменты карт, а не текст чужой карты."""
    store = _store(tmp_path)
    try:
        hits = search(store, "тех карта 202")
        assert hits, "выдача пуста"
        assert all(hit.kind == "techcard" for hit in hits), [
            (hit.document, hit.page, hit.kind) for hit in hits]
        assert {(hit.document, hit.page) for hit in hits} == {
            (_ENGINE_A, 381), (_ENGINE_A, 410), (_ENGINE_B, 34)}
    finally:
        store.close()


def test_collect_techcard_variants_marks_clarification(tmp_path):
    """Несколько книг — признак «нужно уточнение»; одна книга — нет."""
    store = _store(tmp_path)
    try:
        variants, needs_clarify = collect_techcard_variants(store, "202")
        assert needs_clarify is True
        assert len(variants) == 2
        _variants, needs_clarify = collect_techcard_variants(store, "204")
        assert needs_clarify is False
    finally:
        store.close()


def test_similar_number_is_flagged_not_counted(tmp_path):
    """Близкий номер 204 — пометка, отдельно от списка карт 202."""
    store = _store(tmp_path)
    try:
        variants = card_variants(store, "202")
        assert all(not variant.note for variant in variants)
        similar = similar_card_variants(store, "202", variants)
        assert [(row.document, row.page) for row in similar] == [(_GEN, 39)]
        assert similar[0].note
        assert "ВНЕШНИЙ ОСМОТР" in similar[0].title
        assert all(row.document != _GEN for row in variants)
    finally:
        store.close()


#: Упоминание номера без шапки карты (живой лист РТЭ кн. 1 л. 316:
#: «…согласно технологических карт № 202 разделов 073.00.00 и 072.90.00»).
_MENTION_ONLY = (
    "Ми-8МТВ-1\nРУКОВОДСТВО ПО ТЕХНИЧЕСКОЙ ЭКСПЛУАТАЦИИ\n020.90.00\n"
    "Стр. 5\nПримечания:\n1 Внутренняя консервация топливной и масляной "
    "систем двигателей выполняется согласно технологических карт № 202 "
    "разделов 073.00.00 и 072.90.00 078.00.5700 РЭ1")


def test_exact_number_is_not_similar(tmp_path):
    """Тот же номер близким не считается."""
    store = _store(tmp_path)
    try:
        similar = similar_card_variants(
            store, "202", card_variants(store, "202"))
        assert all(row.document not in (_ENGINE_A, _ENGINE_B, _REGLAMENT)
                   for row in similar)
    finally:
        store.close()


def test_mention_without_card_header_is_not_a_book(tmp_path):
    """Упоминание «карт № 202» в примечаниях — не книга с картой."""
    store = _store(tmp_path)
    try:
        store.upsert_page("РТЭ Ми-8МТВ-1 кн. 1.pdf", 316, "Ми-8МТВ", "", "",
                          _MENTION_ONLY, normalize_for_search(_MENTION_ONLY))
        variants = card_variants(store, "202")
        assert all(variant.document != "РТЭ Ми-8МТВ-1 кн. 1.pdf"
                   for variant in variants)
        # Строк с пустым названием в списке нет.
        assert all(variant.title for variant in variants)
    finally:
        store.close()


def test_suffixed_card_is_not_a_clarification(tmp_path):
    """Номер с буквой («033.40.00a») — конкретная карта, не уточнение."""
    store = _store(tmp_path)
    try:
        rows, similar = techcard_variant_rows(store, "033.40.00a")
        assert rows == []
        assert similar == []
    finally:
        store.close()
