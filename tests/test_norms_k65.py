# -*- coding: utf-8 -*-
"""К-65: маркер «как» целым токеном и короткие обозначения.

Маркер семейства «как» срабатывает только на целые вопросительные
токены («какой», «какие», «каков»…), а не на префикс: «в каких
случаях» и «как снять» — не вопросы-значения. Обозначение из 2+
заглавных букв в исходном вопросе («ПЗУ») не выбрасывается фильтром
длины и остаётся объектом.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pdfgraph.norms import is_value_question  # noqa: E402


def test_kakih_cases_not_value_question():
    """«В каких случаях…» — вопрос про условия, не про норму (К-64)."""
    for question in ("В каких случаях устанавливается ПЗУ",
                     "В каких случаях снимается ПЗУ"):
        ok, _parameter, _objects = is_value_question(question)
        assert ok is False, question


def test_exact_marker_tokens_still_work():
    """Точные маркеры и стем «предел» держат прежние вопросы-значения."""
    ok, parameter, _objects = is_value_question(
        "какое рабочее давление масла в двигателе")
    assert ok is True and parameter == "давление"
    ok, parameter, _objects = is_value_question(
        "каков максимальный расход масла двигателя")
    assert ok is True and parameter == "расход"
    ok, _parameter, _objects = is_value_question(
        "в каких пределах температура масла")
    assert ok is True


def test_short_designator_kept_as_object():
    """Обозначение «ПЗУ» (3 заглавные буквы) не теряется в объектах."""
    ok, parameter, objects = is_value_question(
        "Какое напряжение на ПЗУ?")
    assert ok is True and parameter == "напряжение"
    assert "пзу" in objects


def test_kak_alone_not_marker():
    """Одиночное «как» маркером не считается («как снять ПЗУ»)."""
    ok, _parameter, _objects = is_value_question("как снять ПЗУ")
    assert ok is False
