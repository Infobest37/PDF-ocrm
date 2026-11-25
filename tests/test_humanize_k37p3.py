# -*- coding: utf-8 -*-
"""К-37/п.3: показ назначения ИМ-3А — дословная строка листа, не шапка.

Контракт (решение владельца 25.11.2026, п. 3): на вопросе «Для чего нужен
исполнительный механизм ИМ-3А» показ листа РЭ1 кн.2 (граф-лист 268)
содержит «Исполнительный механизм ИМ-ЗА … предназначен для перепуска
топлива», а не шапку листа.

Причина промаха, закреплённая тестами:

1. лист 268 печатает обозначение кириллической «З» («ИМ-ЗА») — дословное
   сравнение объекта вопроса с текстом его не находит;
2. лидер ранжирования (каталог, л.244) даёт пункт показа без «предназначен»
   — это fallback, а не описание назначения, и показ выглядит как ответ.

Правка: сравнение ТОЛЬКО для поиска объекта в тексте (через двойник «3↔З»
модуля :mod:`pdfgraph.gates`); ``pages.text``, цитаты и проверка
``verify_citations`` дословные и не меняются. Ранжирование не трогается:
выбор листа — К-40/К-41.
"""

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
STORE_SOURCE = REPO_ROOT / "graph.db"

Q_PURPOSE = "Для чего нужен исполнительный механизм ИМ-3А"
DOC_RE1_KN2 = ("Двигатель ТВ3-117 078.00.5700 РЭ1 книга_2 "
               "(изм. от 17.09.2024).pdf")
PAGE_PURPOSE = 268
#: Дословные фрагменты листа 268 (OCR: «ИМ-ЗА» с кириллической «З»).
PURPOSE_HEAD = "Исполнительный механизм ИМ-ЗА"
PURPOSE_TAIL = "предназначен для перепуска топлива"
#: Текст чужого листа (каталог л.244): «ИМ-3А» без глагола назначения.
CATALOG_TEXT = ("Установка и техническое обслуживание ИМ-3А\n"
                "Наименование\nИсполнительный механизм\n6-Кд\n")


class _FakeStore:
    """store.page_text без БД: свой текст на каждый лист."""

    def __init__(self, texts: dict[tuple[str, int], str]):
        self._texts = texts

    def page_text(self, document: str, page: int) -> str:
        return self._texts.get((document, page), "")


def _load_golden_metrics():
    import importlib.util
    import sys

    path = REPO_ROOT / "tests" / "golden" / "metrics.py"
    spec = importlib.util.spec_from_file_location("golden_metrics_k37p3", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def store_copy_k37p3(tmp_path_factory):
    if not STORE_SOURCE.is_file():
        pytest.skip("graph.db отсутствует в корне проекта")
    metrics = _load_golden_metrics()
    dest = tmp_path_factory.mktemp("k37p3_store") / "graph.db"
    metrics.copy_store(STORE_SOURCE, dest)
    return dest



# --- Контракты объекта (без БД) ------------------------------------------

#: Предложение листа 268: обозначение напечатано с кириллической «З».
SENT_268 = ("Исполнительный механизм ИМ-ЗА (в дальнейшем ИМ ст) "
            "предназначен для перепуска топлива")


def test_contains_term_finds_cyrillic_z():
    """«им-3а» вопроса не находит «ИМ-ЗА» листа — нужен двойник 3↔З."""
    from pdfgraph.humanize import _contains_term

    assert _contains_term("Исполнительный механизм ИМ-3А", "им-3а")
    assert not _contains_term("Исполнительный механизм ИМ-ЗА", "им-3а")


def test_cyrillic_z_digit_lookahead_maps_z_for_ocr_forms():
    """Двойник 3↔З ловит и форму «З» + цифра («ИМ-ЗА1»).

    Старое правило («З» с последующей цифрой) не видит «ИМ-ЗА»: цифры
    после «З» нет, только буква «А». Новое — цифра в том же токене.
    """
    from pdfgraph.gates import _fold_homoglyphs

    assert _fold_homoglyphs("ИМ-ЗА") == "им-за"
    assert _fold_homoglyphs("ТВЗ-117") == "тв3-117"
    assert _fold_homoglyphs("ИМ-ЗА1") == "им-3а1"
    assert _fold_homoglyphs("ВОЗ") == "воз"
    assert _fold_homoglyphs("ПОСТАВКА") == "поставка"


def test_fold_token_with_literal():
    """Токен с цифрой: «З» → «3»; без цифры токен не меняется."""
    from pdfgraph import gates as g

    assert g._fold_token("ИМ-ЗА1") == "ИМ-3А1"
    assert g._fold_token("ИМ-ЗА") == "ИМ-ЗА"


def test_designator_in_text_cyrillic_z():
    """Признание обозначения на листе: «ИМ-3А» ↔ «ИМ-ЗА», ИМ-47 не свой."""
    from pdfgraph.gates import _designator_in_text

    assert _designator_in_text(SENT_268, "ИМ-3А")
    assert not _designator_in_text("Проверьте ИМ-47 по карте", "ИМ-3А")
    assert not _designator_in_text(SENT_268, "ИМ-47")


def test_question_designator_is_im3a():
    """Объект вопроса ИМ-3А распознаётся как обозначение (К-37/п.3)."""
    from pdfgraph.humanize import _question_designators

    assert _question_designators(Q_PURPOSE) == ["ИМ-3А"]
    assert _question_designators("для чего нужен автопилот") == []


def test_explain_items_page268_double_branch():
    """Лист 268: связка «ИМ-ЗА … предназначен» найдена, пункт по тиру 1."""
    from pdfgraph.humanize import explain_display_items

    text = ("РУКОВОДСТВО ПО ЭКСПЛУАТАЦИИ\n"
            "ИСПОЛНИТЕЛЬНЫЙ МЕХАНИЗМ - ОПИСАНИЕ И РАБОТА\n"
            "Т. Общая часть\n"
            "Исполнительный механизм ИМ-ЗА (в дальнейшем ИМ ст) "
            "предназначен для перепуска топлива\n"
            "высокого давления на слив при подаче электрического сигнала.\n")
    store = _FakeStore({(DOC_RE1_KN2, PAGE_PURPOSE): text})
    items, purpose_found = explain_display_items(
        store, Q_PURPOSE, DOC_RE1_KN2, PAGE_PURPOSE)
    assert purpose_found is True, "связка назначения обязана найтись"
    joined = " ".join(items)
    assert PURPOSE_HEAD in joined
    assert PURPOSE_TAIL in joined


def test_explain_items_catalog_page_has_no_purpose():
    """Лист-таблица (л.244): «ИМ-3А» есть, глагола назначения нет — fallback."""
    from pdfgraph.humanize import explain_display_items

    store = _FakeStore({("Каталог КДЭ.pdf", 244): CATALOG_TEXT})
    items, purpose_found = explain_display_items(
        store, Q_PURPOSE, "Каталог КДЭ.pdf", 244)
    assert purpose_found is False
    assert items, "fallback обязан что-то показать"



# --- Живой лист 268 (копия graph.db) -------------------------------------

def test_live_page268_display_is_purpose_line(store_copy_k37p3):
    """Критерий К-37 п. 3: показ листа 268 — строка назначения, не шапка."""
    from pdfgraph.humanize import explain_display_items
    from pdfgraph.store import Store

    store = Store(str(store_copy_k37p3))
    try:
        text = store.page_text(DOC_RE1_KN2, PAGE_PURPOSE)
        items, purpose_found = explain_display_items(
            store, Q_PURPOSE, DOC_RE1_KN2, PAGE_PURPOSE)
    finally:
        store.close()
    assert PURPOSE_HEAD in text, "лист 268 печатает «ИМ-ЗА» дословно"
    assert purpose_found is True
    joined = " ".join(items)
    assert PURPOSE_HEAD in joined
    assert PURPOSE_TAIL in joined
    assert not joined.lower().startswith("руководство по")


def test_live_explain_display_prefers_purpose_sheet(store_copy_k37p3):
    """Показ берёт лист назначения из топ-5, даже если лидер — каталог.

    Ранжирование не меняется (лидер по-прежнему может быть каталогом —
    выбор листа решают К-40/К-41); слой показа обязан показать описание
    назначения с листа 268 и его цитатой, а не fallback лидера.
    """
    from pdfgraph.answer import build_answer
    from pdfgraph.humanize import explain_display
    from pdfgraph.store import Store
    from pdfgraph.verify import verify_citations

    store = Store(str(store_copy_k37p3))
    try:
        answer = build_answer(store, Q_PURPOSE, None)
        display = explain_display(store, answer)
        checks = verify_citations(answer, store)
    finally:
        store.close()
    assert display is not None, "explain-показ должен применяться"
    assert f"лист {PAGE_PURPOSE}" in display["source"], display["source"]
    joined = " ".join(display["items"])
    assert PURPOSE_HEAD in joined
    assert PURPOSE_TAIL in joined
    assert display["note"] == "", "пометка fallback не нужна"
    assert checks and all(check.ok for check in checks), "verify зелёный"
