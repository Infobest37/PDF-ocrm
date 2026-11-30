# -*- coding: utf-8 -*-
"""К-45: гомоглиф «З»/«3» в обозначении — цифровой вариант в теле индекса.

Дефект Д1 (карточка К44): на л.268 РЭ1 кн.2 OCR прочитал «ИМ-3А» как
«ИМ-ЗА»; тело индекса содержит «им-за», запрос даёт «им-3а» — лист не
находится. Гейт обозначений «З» и «3» уже приравнивает (gates.py:471
``_has_z_variant``), рассогласован только поисковый индекс.

Правило К-45 (вариант A′, дополнение, не замена): в тело индекса к
исходному токену добавляется его цифровой вариант «З→3». Исходный токен
остаётся, поэтому ни одно совпадение, работавшее до правки, не исчезает.

Триггер уточнён замером на копии базы 26.11.2026: признак «токен в
ВЕРХНЕМ регистре» на OCR-тексте даёт 629 вариантов, среди них обрубки
слов («ЗАБО-», «ЗАВОД-»). Рабочий признак — есть цифра ИЛИ буквенная
основа токена уже встречается в цифровом токене корпуса (277 вариантов,
«ИМ-ЗА» проходит). Правило поэтому корпус-зависимо: при сборке базы
работает только триггер «есть цифра», полный вариант применяет
обязательный после сборки ``reindex-text``; расхождения нет, reindex
пересобирает тело целиком.
"""

import sqlite3

import pytest

from pdfgraph.query import search
from pdfgraph.store import Store
from pdfgraph.textclean import designator_z_variants, search_body
from pdfprepare.normalize import normalize_for_search

#: Лист с OCR-ошибкой: «ИМ-3А» распознан как «ИМ-ЗА» (кириллица З).
OCR_PAGE_268 = (
    "Механизм исполнительный ИМ-ЗА предназначен для перепуска воздуха "
    "в системе кондиционирования."
)


# --- правило: какие токены получают цифровой вариант -------------------------


def test_z_designator_gets_digit_variant():
    """«ИМ-ЗА» (OCR) → вариант «им-3а»; основа «им» есть в цифровых токенах."""
    variants = designator_z_variants(
        "Механизм исполнительный ИМ-ЗА предназначен для перепуска",
        digit_bases={"ИМ", "ТВ"},
    )
    assert [v.lower() for v in variants] == ["им-3а"]


def test_designator_with_digits_gets_variant():
    """«ТВЗ-117» содержит цифры — получает вариант «тв3-117»."""
    variants = designator_z_variants("двигатель ТВЗ-117", digit_bases=set())
    assert [normalize_for_search(v) for v in variants] == ["тв3-117"]


@pytest.mark.parametrize("text", [
    "поставили из-за отсутствия давления",   # строчные буквы — не обозначение
    "СЕВЕРО-ЗАПАДНЫЙ район",                 # слово целиком прописными, длинное
    "агрегат МУ-615",                        # нет буквы «З»
    "давление масла в системе",              # нет дефиса
])
def test_ordinary_words_produce_no_variant(text):
    assert designator_z_variants(text, digit_bases={"ИМ", "ТВ"}) == []


def test_rare_base_without_digits_corpus_stays_alone():
    """Основа не встречается в цифровых токенах корпуса — варианта нет.

    Консервативная сторона: промах остаётся промахом, но мусорного токена
    в индексе не появляется.
    """
    assert designator_z_variants("агрегат ХЗ-АБ", digit_bases={"ИМ"}) == []


def test_variants_are_homoglyph_only():
    """Только «З→3»: пары «О↔0», «Ч↔4» не добавляются (гейт их не знает)."""
    variants = designator_z_variants("АГБ-ЗК-З0", digit_bases=set())
    assert [normalize_for_search(v) for v in variants] == ["агб-3к-30"]


# --- тело индекса: вариант ДОБАВЛЯЕТСЯ, исходный токен остаётся ------------


def test_search_body_keeps_original_token():
    """Вариант A′: исходное «им-за» в теле остаётся, добавлен «им-3а»."""
    body = search_body(OCR_PAGE_268, digit_bases={"ИМ"})
    assert "им-за" in body.split()
    assert "им-3а" in body.split()
    # Исходная часть тела не меняется — только дописаны варианты.
    assert body.startswith(normalize_for_search(OCR_PAGE_268))


def test_search_body_without_variants_equals_plain_body():
    """Нет обозначений с «З» — тело байт-в-байт как раньше."""
    text = "Давление масла не менее 2 кгс/см2 в системе"
    assert search_body(text, digit_bases={"ИМ"}) == normalize_for_search(text)


def test_search_body_is_idempotent_after_reindex():
    """Повторная сборка тела от того же текста даёт то же тело."""
    first = search_body(OCR_PAGE_268, digit_bases={"ИМ"})
    assert search_body(OCR_PAGE_268, digit_bases={"ИМ"}) == first


# --- сквозной: вопрос с цифрой находит лист с OCR-«З» ----------------------


def test_question_with_digit_finds_ocr_z_page(tmp_path):
    """«для чего предназначен им-3а» → лист 268 в выдаче. Без правки — пусто."""
    store = Store(str(tmp_path / "k45-scope.db"))
    try:
        store.upsert_page(
            "РЭ1 кн.2.pdf", 268, "Ми-8МТВ", "021.00.00", "021.24.00",
            OCR_PAGE_268, search_body(OCR_PAGE_268, digit_bases={"ИМ"}),
        )
        other = "Лист про гидросистему и её агрегаты, к механизму не относится."
        store.upsert_page(
            "РЭ1 кн.1.pdf", 40, "Ми-8МТВ", "029.00.00", "029.11.00",
            other, search_body(other, digit_bases={"ИМ"}),
        )
        hits = search(store, "для чего предназначен ИМ-3А")
        assert hits, "запрос с цифрой не нашёл лист с OCR-«З»"
        assert hits[0].page == 268
    finally:
        store.close()


def test_question_with_letter_z_still_finds_page(tmp_path):
    """Пользователь переписал написание с листа («ИМ-ЗА») — тоже находит."""
    store = Store(str(tmp_path / "k45-scope-z.db"))
    try:
        store.upsert_page(
            "РЭ1 кн.2.pdf", 268, "Ми-8МТВ", "021.00.00", "021.24.00",
            OCR_PAGE_268, search_body(OCR_PAGE_268, digit_bases={"ИМ"}),
        )
        hits = search(store, "для чего предназначен ИМ-ЗА")
        assert hits and hits[0].page == 268
    finally:
        store.close()


# --- сбор корпусных основ --------------------------------------------------


def test_digit_bases_from_connection_reads_index():
    """Основа собирается из цифровых токенов тела индекса (для reindex)."""
    from pdfgraph.textclean import digit_bases_from_connection

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE pages_fts (body TEXT)")
        conn.executemany(
            "INSERT INTO pages_fts (body) VALUES (?)",
            [("механизм им-3а перепуск",), ("двигатель тв3-117 ремонт",)],
        )
        assert digit_bases_from_connection(conn) == {"ИМ", "ТВ"}
    finally:
        conn.close()

