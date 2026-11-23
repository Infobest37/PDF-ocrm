# -*- coding: utf-8 -*-
"""К-32: первая строка ответа — смысл листа, а не шапка книги.

Живой дефект (РЭ1 кн.2 л.126, вопрос «что такое насос-регулятор НР-3»):
`answer_text` начинался со строки «РУКОВОДСТВО ПО ТЕХНИЧЕСКОЙ
ЭКСПЛУАТАЦИИ» — это колонтитул книги, а не ответ. Настоящее определение
лежит ниже на том же листе: «Насос-регулятор … предназначен для подачи и
дозировки топлива».

Причина (замер по `graph.db`, 23.11.2026): шапка книги — пара
`TB3-117` + `РУКОВОДСТВО ПО ТЕХНИЧЕСКОЙ ЭКСПЛУАТАЦИИ`, но на л.126
первые две строки листа — «2,9 275» и «—», поэтому сравнение пары первых
строк (`_header_key`) не совпало и колонтитул остался в абзаце.

Контракты:
- строка колонтитула, встречающаяся как первая-третья строка других
  листов того же документа, в абзац не попадает, даже если сама она
  стоит не первой строкой листа;
- значимая строка с маркой («TB3-117» в шапке техкарты) не выпадает из
  текста, если она несёт смысл вопроса;
- `Claim.text` и дословность цитаты не меняются (инвариант §1 п.2).
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pdfgraph.humanize import lead_paragraph  # noqa: E402

#: Живой лист РЭ1 кн.2 л.126: шапка стоит пятой строкой (как в базе).
PAGE_126 = (
    "2,9 275\n"
    "—\n"
    "VASO д\n"
    "183-117\n"
    "РУКОВОДСТВО ПО ТЕХНИЧЕСКОЙ ЭКСПЛУАТАЦИИ\n"
    "НАСОС-РЕГУЛЯТОР - ОПИСАНИЕ И РАБОТА\n"
    "I. Общая часть.\n"
    "Г.Т. Насос-регулятор (см. рис. Ги 2) предназначен для подачи "
    "и дозировки топлива на всех\n"
    "режимах работы двигателя, включая запуск.\n"
)
#: Соседние листы той же книги: шапка там стоит первыми строками.
NEIGHBOUR = "TB3-117\nРУКОВОДСТВО ПО ТЕХНИЧЕСКОЙ ЭКСПЛУАТАЦИИ\nСОДЕРЖАНИЕ\n"


class _Store:
    """Подделка store: лист-лидер и соседние листы того же документа."""

    def __init__(self, text: str, neighbours: list[str]):
        self._text = text
        self._neighbours = neighbours

    def page_text(self, _document: str, _page: int) -> str:
        return self._text

    @property
    def _connection(self):
        return _Connection(self._neighbours)


class _Connection:
    """Минимальная подделка соединения: только выборка текстов листов."""

    def __init__(self, texts: list[str]):
        self._texts = texts

    def execute(self, _sql: str, _params):
        return _Cursor(self._texts)


class _Cursor:
    def __init__(self, texts: list[str]):
        self._texts = texts

    def fetchall(self):
        return [(text,) for text in self._texts]


def _fragment():
    return type("F", (), {"document": "РЭ1 кн.2.pdf", "page": 126})()


def test_lead_paragraph_starts_with_definition_not_running_header():
    """К-32: абзац начинается с определения; колонтитула в начале нет."""
    paragraph, _fallback = lead_paragraph(
        _Store(PAGE_126, [NEIGHBOUR, NEIGHBOUR]), "что такое насос-регулятор",
        _fragment())
    start = paragraph[:160]
    assert "РУКОВОДСТВО ПО ТЕХНИЧЕСКОЙ ЭКСПЛУАТАЦИИ" not in start, start
    assert "предназначен" in start
    # Первая содержательная строка — заголовок раздела листа, а не шапка.
    assert paragraph.splitlines()[0].startswith("НАСОС-РЕГУЛЯТОР"), start


def test_running_header_does_not_break_page_without_it_on_top():
    """К-32: шапка распознаётся, даже если на листе она не первая строка."""
    paragraph, _fallback = lead_paragraph(
        _Store(PAGE_126, [NEIGHBOUR] * 5), "насос-регулятор НР",
        _fragment())
    assert "ЭКСПЛУАТАЦИИ" not in paragraph
    assert "НАСОС-РЕГУЛЯТОР" in paragraph


def test_ocr_distorted_header_is_removed_by_similarity():
    """К-32: «РУНОВОДСТВО ПО ТЕХНИЧЕСНОЯ» — та же шапка, что у соседей.

    Живой случай: именно так OCR прочитал шапку на л.126 (замер по
    `graph.db`, 23.11.2026), поэтому точное сравнение её не ловило.
    """
    distorted = (
        "2,9 275\n"
        "—\n"
        "РУНОВОДСТВО ПО ТЕХНИЧЕСНОЯ ЭКСПЛУАТАЦИИ\n"
        "I. Штуцер подвода рабочего давления топлива от насоса\n"
    )
    paragraph, _fallback = lead_paragraph(
        _Store(distorted, [NEIGHBOUR] * 5), "насос-регулятор",
        _fragment())
    assert "ЭКСПЛУАТАЦИИ" not in paragraph, paragraph
    assert paragraph.startswith("I. Штуцер"), paragraph


def test_latinised_header_is_removed():
    """К-32: OCR прочитал шапку латиницей — строка всё равно шапка.

    Живой случай л.107 РЭ1 кн.2: «PYHOSOLCTBO ПО ТЕХНИЧЕСКОЙ
    SHKCIIYATALHH» (24 латинские буквы из 37); похожесть с шапкой всего
    0.36, поэтому правило «больше половины латиницы» и подстановка
    латиница→кириллица.
    """
    latinised = (
        "TB3-117\n"
        "PYHOSOLCTBO ПО ТЕХНИЧЕСКОЙ SHKCIIYATALHH\n"
        "I. Штуцер подвода рабочего давления топлива от насоса\n"
    )
    paragraph, _fallback = lead_paragraph(
        _Store(latinised, [NEIGHBOUR] * 5), "насос-регулятор",
        _fragment())
    assert "SHKCIIYATALHH" not in paragraph, paragraph
    assert paragraph.startswith("I. Штуцер"), paragraph



