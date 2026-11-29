"""К-58: чистые функции пробника внешней модели (без сети и БД)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

from rag_probe_k58 import extract_quotes, quote_in_text  # noqa: E402


def test_extract_quotes_chevrons_and_quotes():
    text = ('Аппаратура «2ИА-6» измеряет температуру. '
            'В листе сказано: "установлена сдвоенная аппаратура". '
            'Без кавычек не считается.')
    assert extract_quotes(text) == ["2ИА-6", "установлена сдвоенная аппаратура"]


def test_extract_quotes_ignores_empty_and_unclosed():
    assert extract_quotes('«» и «незакрытая') == []


def test_quote_in_text_verbatim():
    page = "На вертолете установлена сдвоенная измерительная аппаратура 2ИА-6."
    assert quote_in_text("сдвоенная измерительная аппаратура 2ИА-6", page)


def test_quote_in_text_normalizes_yo_and_ocr_hyphenation():
    # Лист содержит OCR-перенос «сиг- нал» и «ё»; цитата модели — чистая.
    page = "получающая сиг- нал от параллельно соединенных хромель-алюмелевых термопар"
    assert quote_in_text("получающая сигнал от параллельно соединённых", page)


def test_quote_in_text_rejects_fabrication():
    page = "Блок БСПК предназначен для сравнения показаний авиагоризонтов."
    assert not quote_in_text("блок бспк управляет двигателем", page)
