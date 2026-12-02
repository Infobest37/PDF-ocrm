# -*- coding: utf-8 -*-
"""К74: лист-обрывок не лидер и не в пуле модели (RED до реализации).

Правило замера этапа 1 (``reports/leader_garbage_k74.md``):

Лист-обрывок := ``len(text) < 300`` и ``rescan_features(text)["frag_share"]
>= 0.5``. Метрика — существующая :func:`pdfprepare.quality.rescan_features`
(калибровка 29.10). Длина в одиночку не режет: чистые строки таблиц
дефектов (124–290 знаков, frag 0.12–0.38) лидером остаются.

Контракты карточки:

- лидер-обрывок не остаётся первым: лидером становится следующий
  содержательный лист; состав выдачи и ``score`` не меняются;
- лист-обрывок не попадает в пул модели (:func:`formulate_answer`);
- чистый короткий лист (frag < 0.5) лидером остаётся, порядок прежний;
- выдача без обрывков — байт-в-байт прежняя;
- ``page_kind_verdict`` не поднимает лист-обрывок в лидеры;
- из выдачи лист-обрывок не удаляется: остаётся соседом и в списке листов.

Тексты листов ниже — дословные ``pages.text`` из рабочей базы
(Каталог дефектов Ми-8МТВ кн. 1): л.39 мусорный, л.46/57/17/94 — чистые
короткие строки таблицы дефектов.
"""

from __future__ import annotations

import pytest

from pdfgraph.answer import (demote_shredded_leader, is_shredded_page,
                             page_kind_verdict)
from pdfgraph.query import Fragment
from pdfgraph.store import Store
from pdfprepare.normalize import normalize_for_search
from pdfprepare.quality import rescan_features

AIR = "Ми-8МТВ"
CATALOG = "Каталог дефектов Ми-8МТВ кн. 1 (ПиД) (изм. 1 от 25.05.2010).pdf"
MANUAL = "РТЭ Ми-8МТВ-1 кн. 7 (изм. от 24.08.2023).pdf"
QUESTION = "не запускается ВСУ"

#: Дословный текст л.39: колонки таблицы разрушены OCR, 170 знаков, frag 0.50.
TEXT_SHREDDED = ('ci ВСПОМОГАТЕЛЬНАЯ СИЛОВАЯ 55\n'
                 'Ми-8 МТВ-1 УСТАНОВКА\n'
                 '049.10.01 ПРИ НАЖАТИИ НА КНОПКУ "ЗАПУСК" ВСУ\n'
                 'НЕ ЗАПУСКАЕТСЯ\n5\npe | в ©\nCeGe oe\nrs =. TT Е: | мех\n'
                 'a\nee a\nШ — запуск ВСУ\n')
#: Чистая короткая строка таблицы дефектов, 124 знака, frag 0.38.
TEXT_SHORT_CLEAN = ('4 63\nMu-8 МТВ-1 ФЮЗЕЛЯЖ No,\n'
                    '9053.10.01 ПРОБОИНЫ, ТРЕЩИНЫ И ВМЯТИНЫ\n'
                    'ОБШИВКИ ФЮЗЕЛЯЖА\n[п]\nL = |\n'
                    '[п] — осмотр обшивки фюзеляжа\n')
#: Чистая строка дефектов, 131 знак, frag 0.12.
TEXT_SHORT_CLEAN_2 = ('мы ВИНТЫ ВЕРТОЛЕТА Ми-8 МТВ-1\n'
                       '9065.10.06 ЛОПАСТИ НЕСУЩЕГО ВИНТА\n'
                       'ТРЕЩИНЫ СТЕКОЛ КОНТУРНОГО ОГНЯ\n| |\n'
                       '= осмотр стекол контурного огня\n')
#: Содержательный лист: тот же дефект ВСУ с целыми колонками.
TEXT_SOLID = ("049.10.01 ПРИ НАЖАТИИ НА КНОПКУ «ЗАПУСК» ВСУ НЕ ЗАПУСКАЕТСЯ. "
              "ВОЗМОЖНАЯ ПРИЧИНА: выключены предохранительные переключатели "
              "систем ВСУ. СПОСОБ УСТРАНЕНИЯ: включить предохранительные "
              "переключатели систем ВСУ и повторить запуск. При повторном "
              "отказе проверить контактор электростартера и кабельный пакет.")
TEXT_PURPOSE = ("НАЗНАЧЕНИЕ. Вспомогательная силовая установка предназначена "
                "для запуска двигателей на земле и питания бортовой сети.")


def _store(tmp_path, rows: list[tuple[str, int, str, str]]) -> Store:
    """Store с листами ``(document, page, text, page_kind)``."""
    store = Store(str(tmp_path / "graph.db"))
    for document, page, text, kind in rows:
        store.upsert_page(document, page, AIR, "049.00.00", "", text,
                          normalize_for_search(text))
        if kind:
            store.set_page_kind(document, page, kind)
    return store


def _fragment(store: Store, document: str, page: int,
              score: float = 0.9) -> Fragment:
    """Фрагмент выдачи по листу хранилища (текст — дословный лист)."""
    text = store.page_text(document, page)
    return Fragment(
        document=document, page=page, system_code="049.00.00",
        subsystem_code="", snippet=text, char_start=0, char_end=len(text),
        score=score, kind="semantic",
    )


def _pages(fragments: list[Fragment]) -> list[int]:
    return [fragment.page for fragment in fragments]


# --- 1. Само правило: контрольные листы замера ----------------------------


def test_правило_ловит_мусорный_лист_и_не_трогает_чистые_короткие():
    """Правило замера: л.39 обрывок; л.46/57/17/94 — нет."""
    assert is_shredded_page(TEXT_SHREDDED) is True
    for clean in (TEXT_SHORT_CLEAN, TEXT_SHORT_CLEAN_2, TEXT_SOLID,
                  TEXT_PURPOSE):
        assert is_shredded_page(clean) is False, clean[:40]


def test_длинный_лист_с_обрывками_не_считается_обрывком():
    """Порог длины обязателен: у Д10 и деревьев SAFIR frag тоже высокий."""
    long_noisy = "pe | в © oe rs = TT Е: | мех ee ae " * 20
    assert len(long_noisy) >= 300
    assert rescan_features(long_noisy)["frag_share"] >= 0.5
    assert is_shredded_page(long_noisy) is False


def test_пустой_и_короткий_чистый_текст_не_обрывок():
    """Пустой лист — граница раздела, не мусор (.clinerules §4)."""
    assert is_shredded_page("") is False
    assert is_shredded_page("ФЮЗЕЛЯЖ") is False


# --- 2. Лидер: обрывок уступает следующему содержательному листу ---------


def test_лидер_обрывок_уступает_следующему_листу(tmp_path):
    """Список [л.39 обрывок, л.46] → лидер л.46, состав и score прежние."""
    store = _store(tmp_path, [
        (CATALOG, 39, TEXT_SHREDDED, "other"),
        (CATALOG, 46, TEXT_SHORT_CLEAN, "faults"),
        (MANUAL, 90, TEXT_SOLID, "faults"),
    ])
    fragments = [_fragment(store, CATALOG, 39, 1.0),
                 _fragment(store, CATALOG, 46, 0.999),
                 _fragment(store, MANUAL, 90, 0.670)]

    ordered = demote_shredded_leader(store, fragments)

    assert _pages(ordered) == [46, 90, 39]
    assert set(map(id, ordered)) == set(map(id, fragments))
    assert [f.score for f in ordered] == [0.999, 0.670, 1.0]


def test_обрывок_не_удаляется_из_выдачи(tmp_path):
    """Запрет только на лидерство: лист остаётся в списке листов."""
    store = _store(tmp_path, [
        (CATALOG, 39, TEXT_SHREDDED, "other"),
        (MANUAL, 90, TEXT_SOLID, "faults"),
    ])
    fragments = [_fragment(store, CATALOG, 39, 1.0),
                 _fragment(store, MANUAL, 90, 0.8)]

    ordered = demote_shredded_leader(store, fragments)

    assert len(ordered) == 2
    assert 39 in _pages(ordered)


def test_лидер_без_обрывков_порядок_прежний(tmp_path):
    """Нет обрывков — возврат байт-в-байт: тот же объект списка."""
    store = _store(tmp_path, [
        (CATALOG, 46, TEXT_SHORT_CLEAN, "faults"),
        (CATALOG, 57, TEXT_SHORT_CLEAN_2, "faults"),
    ])
    fragments = [_fragment(store, CATALOG, 46, 0.99),
                 _fragment(store, CATALOG, 57, 0.98)]

    ordered = demote_shredded_leader(store, fragments)

    assert ordered is fragments
    assert _pages(ordered) == [46, 57]


def test_чистый_короткий_лист_остаётся_лидером(tmp_path):
    """124 знака, frag 0.38 — это строка таблицы дефектов, не обрывок."""
    store = _store(tmp_path, [
        (CATALOG, 46, TEXT_SHORT_CLEAN, "faults"),
        (MANUAL, 90, TEXT_SOLID, "faults"),
    ])
    fragments = [_fragment(store, CATALOG, 46, 0.99),
                 _fragment(store, MANUAL, 90, 0.80)]

    ordered = demote_shredded_leader(store, fragments)

    assert _pages(ordered) == [46, 90]


def test_все_листы_обрывки_порядок_прежний(tmp_path):
    """Спускать некого — поведение как при отсутствии подходящего типа."""
    store = _store(tmp_path, [
        (CATALOG, 39, TEXT_SHREDDED, "other"),
        (CATALOG, 40, TEXT_SHREDDED, "other"),
    ])
    fragments = [_fragment(store, CATALOG, 39, 1.0),
                 _fragment(store, CATALOG, 40, 0.9)]

    ordered = demote_shredded_leader(store, fragments)

    assert _pages(ordered) == [39, 40]


def test_недоступный_текст_листа_не_считается_обрывком(tmp_path):
    """Ошибка чтения листа — не повод двигать порядок (безопасная сторона)."""
    store = _store(tmp_path, [(MANUAL, 90, TEXT_SOLID, "faults")])
    fragments = [_fragment(store, MANUAL, 90, 0.9),
                 _fragment(store, MANUAL, 999, 0.8)]

    ordered = demote_shredded_leader(store, fragments)

    assert _pages(ordered) == [90, 999]


# --- 3. Вердикт типа листа не поднимает обрывок --------------------------


def test_page_kind_не_поднимает_обрывок_в_лидеры(tmp_path):
    """Дефект: лидер каталог, л.39 обрывок — поднимается содержательный."""
    store = _store(tmp_path, [
        (CATALOG, 39, TEXT_SHREDDED, "catalog"),
        (CATALOG, 46, TEXT_SHORT_CLEAN, "faults"),
    ])
    fragments = [_fragment(store, CATALOG, 39, 1.0),
                 _fragment(store, CATALOG, 46, 0.99)]

    outcome = page_kind_verdict(store, QUESTION, fragments)

    assert outcome.decision != "promote" or outcome.fragments[0].page == 46


# --- 4. Пул модели: обрывок в выдержки не попадает -----------------------


class _Settings:
    """Минимальные настройки модели: ключ есть, сеть не вызывается."""

    api_key = "test-key"
    model = "test-model"
    base_url = "http://127.0.0.1:1"
    timeout = 1.0


def test_обрывок_не_попадает_в_пул_модели(tmp_path, monkeypatch):
    """formulate_answer видит выдержки без листа-обрывка (л.39)."""
    import pdfgraph.rag_fusion as rag_fusion

    store = _store(tmp_path, [
        (CATALOG, 39, TEXT_SHREDDED, "other"),
        (MANUAL, 90, TEXT_SOLID, "faults"),
    ])
    fragments = [_fragment(store, CATALOG, 39, 1.0),
                 _fragment(store, MANUAL, 90, 0.8)]
    seen: dict[str, str] = {}

    def fake_call(settings, messages):
        seen["prompt"] = messages[-1]["content"]
        return "ВСУ не запускается при выключенных переключателях."

    monkeypatch.setattr(rag_fusion, "_call_llm", fake_call)

    rag_fusion.formulate_answer(store, QUESTION, fragments,
                                settings=_Settings())

    assert "CeGe oe" not in seen["prompt"]
    assert "rs =. TT" not in seen["prompt"]
    assert "предохранительные переключатели" in seen["prompt"]


def test_пул_из_одних_обрывков_не_зовёт_модель(tmp_path, monkeypatch):
    """Все листы — обрывки: пул пуст, модель не вызывается вовсе."""
    import pdfgraph.rag_fusion as rag_fusion

    store = _store(tmp_path, [(CATALOG, 39, TEXT_SHREDDED, "other")])
    fragments = [_fragment(store, CATALOG, 39, 1.0)]
    calls: list[int] = []

    def fake_call(settings, messages):
        calls.append(1)
        return "текст"

    monkeypatch.setattr(rag_fusion, "_call_llm", fake_call)

    result = rag_fusion.formulate_answer(store, QUESTION, fragments,
                                         settings=_Settings())

    assert result is None
    assert calls == []


def test_выдача_без_обрывков_пул_модели_прежний(tmp_path, monkeypatch):
    """Нет обрывков — в выдержки идут те же листы, что и раньше."""
    import pdfgraph.rag_fusion as rag_fusion

    store = _store(tmp_path, [
        (CATALOG, 46, TEXT_SHORT_CLEAN, "faults"),
        (MANUAL, 90, TEXT_SOLID, "faults"),
    ])
    fragments = [_fragment(store, CATALOG, 46, 0.99),
                 _fragment(store, MANUAL, 90, 0.8)]
    seen: dict[str, str] = {}

    def fake_call(settings, messages):
        seen["prompt"] = messages[-1]["content"]
        return "Пробоины обшивки осматривают."

    monkeypatch.setattr(rag_fusion, "_call_llm", fake_call)

    rag_fusion.formulate_answer(store, QUESTION, fragments,
                                settings=_Settings())

    assert f"лист 46" in seen["prompt"]
    assert "лист 90" in seen["prompt"]
