# -*- coding: utf-8 -*-
"""Ф2.5: карточка технологической карты — короткий структурированный блок.

Модуль без побочных эффектов: только читает текст листа и собирает
структуру для отображения. Цитаты (Claim.text) и verify не затрагивает.

Поля карточки:

- ``number`` — номер карты в канонической форме («035.10.00e», с индексом
  «033.10.00а1» — Ф2.8);
- ``title``  — наименование работы: текст после маркера «Наименование
  работы» (регистр и ё/е не важны, двоеточие опционально) до следующего
  раздела листа; переносы строк OCR схлопываются — содержимое дословное;
  маркера нет — пустая строка, не выдумывается;
- ``labor``  — трудоёмкость: строка «Трудоемкость/Трудоёмкость», из неё
  «N,N чел.ч»; маркера или числа нет — пустая строка;
- ``sheets`` — листы карты: документ, лист, роль-подпись
  («как выполняется» / «когда выполняется», Ф1.9б);
- ``applicability`` — пометка применимости (Ф2.8): карта найдена только
  в дополнении — «карта из дополнения Д-1697; применима к бортам …;
  для остальных бортов — базовая карта в …»; иначе пустая строка.
"""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass, field

from pdfgraph import documents as documents_table
from pdfgraph.gates import (_card_suffix_in_text, card_number_occurrences,
                            card_suffix_occurrences)
from pdfgraph.query import (ROLE_MANUAL, _role_row_key, _techcard_matches,
                            document_role, parse_techcard_query)
from pdfgraph.store import Store

#: Диапазон листов карты-числа: «На страницах 709...713/714» (Б6/Ф1.36б).
#: Между числами — две и более точки или «…» (OCR), после последнего —
#: дробь «/714» игнорируется; берутся первый и последний листы.
_PAGE_RANGE_RE = re.compile(
    r"на\s+страницах\s+0*(\d{2,4})\s*[.…]{2,}\s*0*(\d{2,4})(?:\s*/\s*\d+)?",
    re.IGNORECASE)
#: Код раздела в правом нижнем углу листа: ATA-код в последних строках
#: (Б6/Ф1.36б: у карт-чисел кода в шапке нет — только в углу).
_SECTION_CODE_RE = re.compile(r"(?<![\d.])(\d{2,3}\.\d{2}\.\d{2})(?![\d.])")
#: Маркер наименования работы: регистр не важен, ё/е эквивалентны,
#: двоеточие после маркера опционально (OCR его теряет и добавляет).
_TITLE_MARKER_RE = re.compile(r"наименование\s+работы\s*:?\s*", re.IGNORECASE)
#: К-68: знаки OCR-переноса на конце строки (обычный минус, дефис,
#: неразрывный дефис, короткое и длинное тире).
_WRAP_DASHES = "-\u2010\u2011\u2013\u2014"
#: Маркеры трудоёмкости: OCR даёт «Трудоемкость» через «е» и с запятой.
_LABOR_MARKER_RE = re.compile(r"трудое?мкость\s*:?[,\s]*", re.IGNORECASE)
#: Начала следующих разделов листа — на них срез заголовка заканчивается.
_SECTION_MARKS = (
    "трудое?мкость",
    "содержание операции",
    "контрольно-проверочн",
    "работы, выполняемые",
    "работы, выполняемые при отклонениях",
    "примечание\\.",
)
_SECTION_MARK_RE = re.compile(
    "|".join(_SECTION_MARKS), re.IGNORECASE)
#: Трудоёмкость: число + «чел.ч»/«чел.-ч»/«чел ч» (точка/дефис от OCR).
_LABOR_VALUE_RE = re.compile(r"\d+[.,]\d+\s*чел[.\s-]*ч", re.IGNORECASE)
#: Подпись роли листа в карточке: короткая форма (без «карта,») —
#: роли в выдаче описывает ROLE_LABELS (Ф1.9б).
_SHEET_ROLES = {
    "manual": "как выполняется",
    "reglament": "когда выполняется",
}


@dataclass
class CardSheet:
    """Лист карты в карточке: документ, лист, подпись роли.

    ``part`` — метка многолистовой карты (Ф2.9): «начало карты» на первом
    листе и «продолжение» на следующих подряд; у одностраничной карты и
    листов-регламента вне цепочки продолжений — пустая строка.
    """

    document: str
    page: int
    role: str
    part: str = ""


@dataclass
class TechCard:
    """Карточка карты: номер, наименование, трудоёмкость, листы."""

    number: str
    title: str = ""
    labor: str = ""
    #: Б6/Ф1.36б: код раздела из правого нижнего угла листа шапки;
    #: у карт РТЭ с кодом в шапке пусто (код и так в номере).
    section: str = ""
    sheets: list[CardSheet] = field(default_factory=list)
    #: Ф2.8: пометка применимости для карты, найденной только в
    #: дополнении; пустая строка — обычная карта основной книги.
    applicability: str = ""


def _join_wrapped(segment: str) -> str:
    """Собрать строку листа в одну строку, сшив OCR-переносы (К-68).

    В карте название работы печатается узкой колонкой и переносится по
    слогам: «стекол внешнего осветитель-␤ного и светосигнального обо-␤
    рудования». Простой склейки строк через пробел мало — остаётся
    «осветитель- ного», и наименование обрывается на первом же «- ».

    Правило: если строка кончается дефисом (или знаками переноса OCR:
    «‐», «‑», «–», «—»), а следующая начинается со строчной буквы — это
    перенос внутри слова, склеиваем БЕЗ дефиса и без пробела. Тот же
    дефис, за которым идёт заглавная буква или цифра, остаётся знаком
    тире и склеивается пробелом: слово не ломается.
    """
    lines = [line.strip() for line in segment.splitlines() if line.strip()]
    if not lines:
        return ""
    result = lines[0]
    for raw in lines[1:]:
        previous = result.rstrip()
        head = raw[0]
        if previous and previous[-1] in _WRAP_DASHES \
                and head.islower() and len(previous) > 1:
            # Перенос внутри слова: «осветитель-» + «ного» → «осветительного».
            result = previous[:-1] + head + raw[1:]
            continue
        if previous.endswith(tuple(_WRAP_DASHES)) and head.isupper():
            # Тире: дефис остаётся, следующее слово отделяется пробелом.
            result = f"{previous} {raw}"
            continue
        result = f"{previous} {raw}"
    result = " ".join(result.split())
    return result


def _heal_split_columns(title: str) -> str:
    """Сшить обрывок слова, у которого продолжение уехало вбок (К-68).

    На части сканов название работы набрано в две колонки, и OCR читает
    их вперемешку:

        Осмотр светофильтров и сте- Трудоемкость, 033.40.00 a
        кол внешнего …

    Первая колонка обрывается на «сте-», продолжение «кол» стоит дальше
    в той же строке или строкой ниже. Раньше название кончалось на «сте-».
    Правило узкое: если кусок строки кончается переносом, ищем дальше
    слово, которое начинается с обрывка (без цифр — они бывают только в
    кодах и трудоёмкости), и склеиваем. Не нашли — обрывок остаётся как
    есть: лучше видимый обрыв, чем выдуманное слово.
    """
    words = title.split()
    if len(words) < 2:
        return title
    for index, word in enumerate(words[:-1]):
        # Кусок слова короче 2 букв продолжения не ищет: «и-», «в-» —
        # это дефис-тире, а не перенос («сте-» = 4 знака, проходит).
        if not word.endswith(tuple(_WRAP_DASHES)) or len(word) < 3:
            continue
        fragment = word[:-1].split(" ")[-1]
        if len(fragment) < 2:
            continue
        for offset in range(index + 1, len(words)):
            candidate = words[offset].strip(" ,;:.()")
            # Продолжение — короткий кусок русского слова без цифр: в
            # «сте- … кол» это «кол» (сте-кол-…), а не «Трудоемкость» и
            # не код карты. Берём первое такое слово после обрывка.
            if not candidate or len(candidate) > 6 \
                    or not _is_cyrillic_word(candidate):
                continue
            healed = words[:index] + [fragment + candidate] + words[offset + 1:]
            # Найденные части боковых граф (трудоёмкость, код карты)
            # выбрасываем из строки: иначе срез по «Трудоемкость» съест
            # уже склеенное название.
            cleaned = [item for item in healed
                       if item not in ("Трудоемкость,", "чел.ч.")
                       and not _is_latin_noise(item)]
            return _strip_column_noise(" ".join(cleaned))
    return title


def _is_latin_noise(word: str) -> bool:
    """Кусок, прочитанный OCR латиницей вместо русских букв («CBETOTEXHUNE-»).

    Слово из 4+ латинских букв — не название работы: русский текст
    читается кириллицей, а латиница в карте встречается только в таких
    искажениях. Короткие латинские знаки («a», «m») сюда не попадают:
    их срезает срез по коду карты.
    """
    core = word.strip(" ,;:.()-")
    return len(core) >= 4 and all(char.isascii() and char.isalpha()
                                  for char in core)


def _is_cyrillic_word(word: str) -> bool:
    """Слово целиком из русских букв («кол», «внешнего»); иначе False."""
    return bool(word) and all("а" <= char.lower() <= "я" or char in "ёЁ"
                              for char in word)


def _strip_column_noise(title: str) -> str:
    """Убрать из названия остатки боковых колонок и граф листа (К-68).

    После сшивки обрывка в строке остаются чужие куски: «Трудоемкость,»,
    код карты «033.40.00 a», «чел.ч.», «Работы, выполняе- Конт.», а также
    слова, прочитанные OCR латиницей («CBETOTEXHUNE» вместо
    «СВЕТОТЕХНИЧЕ-»). Название — только русский текст до первого такого
    куска.
    """
    cut = len(title)
    for marker in _VARIANT_TITLE_STOPS + _COLUMN_NOISE_STOPS:
        found = title.find(marker)
        if 0 < found < cut:
            cut = found
    code = _SECTION_CODE_RE.search(title)
    if code is not None and 0 < code.start() < cut:
        cut = code.start()
    # Кусок с цифрами («0.2» из графы трудоёмкости, «033.40.00») —
    # уже не название: после него идёт чужая колонка.
    for word in title.replace(",", " ").split():
        if any(char.isdigit() for char in word):
            offset = title.find(word)
            if 0 < offset < cut:
                cut = offset
            break
    cleaned = title[:cut].strip(" ,;:.-")
    return cleaned or title.strip(" ,;:.-")


#: К-68: остатки соседних граф после сшивки обрывка.
_COLUMN_NOISE_STOPS = ("Трудоемкость", "Трудоёмкость", "чел.ч", "Конт.",
                       "Работы,")


def _segment_after_marker(text: str, marker: re.Pattern[str]) -> str:
    """Текст после маркера до следующего раздела листа; переносы схлопнуты.

    Ищет маркер в тексте с ё→е (регистр не важен); возвращает часть между
    маркером и ближайшим началом следующего раздела. Маркера нет — ''.
    К-68: сшивка переноса идёт ПО ВСЕМУ хвосту после маркера, а не по
    обрезанному сегменту: на двухколоночных сканах продолжение слова
    («кол» от «сте-») стоит уже за «Трудоемкость», и срез до раздела его
    отрезал бы прежде, чем склейка успеет его найти.
    """
    flat = text.replace("ё", "е").replace("Ё", "Е")
    match = marker.search(flat)
    if match is None:
        return ""
    start = match.end()
    tail = flat[start:]
    healed = _heal_split_columns(_join_wrapped(tail))
    section = _SECTION_MARK_RE.search(healed)
    segment = healed if section is None else healed[:section.start()]
    return segment.strip()


def extract_title(page_text: str) -> str:
    """Наименование работы с листа; маркера нет — пусто."""
    return _segment_after_marker(page_text, _TITLE_MARKER_RE)


def extract_page_range(page_text: str) -> tuple[int, int] | None:
    """Диапазон листов карты из «На страницах N...M» (Б6/Ф1.36б).

    Возвращает (первый, последний); маркера или чисел нет — None, не
    выдумывается.
    """
    match = _PAGE_RANGE_RE.search(page_text)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


def extract_section_code(page_text: str) -> str:
    """Код раздела из правого нижнего угла листа (Б6/Ф1.36б).

    Ищется ATA-код в последних трёх строках листа — у карт-чисел кода
    в шапке нет; при нескольких вхождених берётся последнее (ниже —
    правее). Кода нет — пустая строка.
    """
    lines = [line for line in page_text.splitlines() if line.strip()]
    tail = "\n".join(lines[-3:])
    found = _SECTION_CODE_RE.findall(tail)
    return found[-1] if found else ""


def extract_labor(page_text: str) -> str:
    """Трудоёмкость («0,01 чел.ч») с листа; маркера/числа нет — пусто."""
    segment = _segment_after_marker(page_text, _LABOR_MARKER_RE)
    match = _LABOR_VALUE_RE.search(segment)
    if match is None:
        return ""
    return match.group(0).strip().rstrip(".")


def _base_card_book(store: Store, base: str, letter: str) -> str:
    """Краткое имя руководства с базовой картой (без индекса), Ф2.8.

    Первый по порядку документ-руководство, где встречается карта базы
    ``base`` с буквой ``letter`` без индекса; имя без «.pdf» и ревизии в
    скобках («РТЭ Ми-8МТВ-1 кн. 7»). Базовой карты в корпусе нет — ''.
    """
    for document, _page, _code1, _code2, suffix \
            in _techcard_matches(store, base, None):
        if suffix != letter or document_role(store, document) != ROLE_MANUAL:
            continue
        name = document[:-4] if document.lower().endswith(".pdf") else document
        return re.sub(r"\s*\([^)]*\)", "", name).strip()
    return ""


def _applicability_note(store: Store, base: str, suffix: str,
                        sheets: list[CardSheet]) -> str:
    """Пометка применимости: карта найдена только в дополнении (Ф2.8, п. 4).

    Хотя бы один лист карты из основной книги — '' (карта общая). Все
    листы из дополнений — строка по таблице documents: «карта из
    дополнения <target>; применима к бортам <serials>; для остальных
    бортов — базовая карта в <книга>». Без target/бортов в documents
    (scope equipment до ручной правки) пометка не строится — fail-closed.
    """
    if not sheets:
        return ""
    rows = []
    for document in sorted({sheet.document for sheet in sheets}):
        row = documents_table.get_row(store, document)
        if row is None or row.get("layer") != "supplement":
            return ""
        rows.append(row)
    targets = sorted({row["target"] for row in rows if row.get("target")})
    serials = sorted({part.strip() for row in rows
                      for part in (row.get("applicability_serials")
                                   or "").split(",") if part.strip()})
    if not targets or not serials:
        return ""
    note = (f"карта из дополнения {', '.join(targets)}; "
            f"применима к бортам {', '.join(serials)}")
    book = _base_card_book(store, base, suffix[0])
    if book:
        note += f"; для остальных бортов — базовая карта в {book}"
    return note


def build_card(number: str, store: Store, fragments: list,
               applicability: str = "") -> TechCard:
    """Карточка одного номера карты из techcard-фрагментов выдачи.

    ``fragments`` — фрагменты (kind="techcard"), чей лист относится к этой
    карте (для сводного листа регламента — да, несёт несколько карт);
    порядок фрагментов сохраняется (руководства выше регламента, Ф1.9б).
    Элемент может быть и готовым :class:`CardSheet` с сырой ролью и
    меткой ``part`` (Ф2.9: листы-продолжения без своего фрагмента).
    ``applicability`` — пометка применимости (Ф2.8), вычисляет
    :func:`collect_techcards`.
    """
    sheets = [
        CardSheet(document=fragment.document, page=fragment.page,
                  role=_SHEET_ROLES.get(fragment.role, fragment.role),
                  part=getattr(fragment, "part", ""))
        for fragment in fragments
    ]
    # Название и трудоёмкость — с первого листа-руководства, где они есть;
    # сводный лист регламента маркеров не содержит (Ф2.5: пусто, не выдумывать).
    title = ""
    labor = ""
    for fragment in fragments:
        if fragment.role != "manual":
            continue
        text = store.page_text(fragment.document, fragment.page)
        title = title or extract_title(text)
        labor = labor or extract_labor(text)
        if title and labor:
            break
    return TechCard(number=number, title=title, labor=labor, sheets=sheets,
                    applicability=applicability)


def _with_continuations(store: Store, base: str,
                        entries: list[tuple[str, int, str]],
                        used: set[tuple[str, int]]
                        ) -> list[tuple[str, int, str]]:
    """Приклейка листов-продолжений без повторённого номера (Ф2.9, п. 3).

    Признак продолжения — :meth:`pdfgraph.store.Store.is_continuation`
    (текст «Продолжение») на следующем листе того же документа; лист с
    любой картой той же базы не приклеивается (это сводная таблица или
    следующая карта), занятый другими карточками ответа — тоже.
    """
    result = list(entries)
    for document, page, role in list(entries):
        probe = page
        while True:
            probe += 1
            if (document, probe) in used:
                break
            if not store.is_continuation(document, probe):
                break
            text = store.page_text(document, probe) or ""
            if any(found_base == base for found_base, _suffix, _position
                   in card_suffix_occurrences(text)):
                break
            result.append((document, probe, role))
            used.add((document, probe))
    return result


def _sheet_parts(entries: list[tuple[str, int, str]]) -> list[str]:
    """Метки «начало карты»/«продолжение» по цепочке листов (Ф2.9).

    Продолжение — лист того же документа, следующий за предыдущим листом
    карты; метки ставятся только когда продолжение есть. Порядок entries —
    порядок листов карточки (руководства выше регламента, Ф1.9б).
    """
    parts = [""] * len(entries)
    for index in range(1, len(entries)):
        document, page, _role = entries[index]
        prev_document, prev_page, _prev_role = entries[index - 1]
        if document == prev_document and page == prev_page + 1:
            parts[index] = "продолжение"
    if any(parts) and parts[0] == "":
        parts[0] = "начало карты"
    return parts


def collect_techcards(store: Store, question: str, fragments: list
                      ) -> list[TechCard]:
    """Карточки по запрошенным суффиксам, в порядке запроса (Ф2.5).

    Пустой список — вопрос не про карту с суффиксом или в выдаче нет
    карточных фрагментов (раздел-запрос идёт прежним путём). Ф2.9: карта
    на нескольких листах подряд показывается целиком — продолжения без
    повторённого номера приклеиваются, первый лист метится «начало
    карты», следующие подряд — «продолжение».
    """
    parsed = parse_techcard_query(question)
    if parsed is None or not fragments:
        return []
    base, suffixes = parsed
    tech_fragments = [fragment for fragment in fragments
                      if fragment.kind == "techcard"]
    if "." not in base:
        # Б6/Ф1.36б: карта-число книги по двигателю — без суффиксов.
        return _plain_cards(store, base, tech_fragments)
    if not suffixes or not tech_fragments:
        return []
    # Сначала все листы всех запрошенных карт — занятые ими листы не
    # приклеиваются к чужим карточкам как продолжения.
    found: dict[str, list[tuple[str, int, str]]] = {}
    used: set[tuple[str, int]] = set()
    for suffix in suffixes:
        number = f"{base}{suffix}"
        # Ф2.8: точное совпадение суффикса — базовая карта не собирает
        # листы карты-дополнения с индексом и наоборот.
        entries = [(fragment.document, fragment.page, fragment.role)
                   for fragment in tech_fragments
                   if _card_suffix_in_text(
                       (store.page_text(fragment.document, fragment.page)
                        or "").lower(), number)]
        found[suffix] = entries
        used.update((document, page) for document, page, _role in entries)
    cards: list[TechCard] = []
    for suffix in suffixes:
        entries = _with_continuations(store, base, found[suffix], used)
        parts = _sheet_parts(entries)
        # Сырая роль: build_card сам отображает её в подпись (Ф1.9б).
        sheets = [
            CardSheet(document=document, page=page, role=role, part=part)
            for (document, page, role), part in zip(entries, parts)
        ]
        cards.append(build_card(
            f"{base}{suffix}", store, sheets,
            applicability=_applicability_note(store, base, suffix, sheets)))
    return cards


@dataclass
class CardVariant:
    """К-68: вариант ответа на запрос карты — одна книга.

    ``number`` — запрошенный номер (для близкого номера — фактический
    номер похожей карты); ``title`` — наименование работы с листа;
    ``document``/``page`` — книга и первый лист карты в ней; ``note`` —
    пометка «похожий номер, не эта карта» (пусто у настоящих карт).
    """

    number: str
    title: str
    document: str
    page: int
    note: str = ""


def card_variants(store: Store, number: str,
                  aircraft_type: str | None = None) -> list[CardVariant]:
    """К-68: карты номера ``number`` по книгам — одна строка на книгу.

    Инженер спрашивает «тех карта 202» и почти всегда не знает, из какой
    книги карта: та же нумерация живёт в РЭ двигателя, в РТЭ вертолёта и
    в РТЭ генераторов. Возвращается по строке на книгу (первый лист
    карты, наименование работы), порядок — руководства выше регламента
    (Ф1.9б), внутри — документ и лист. Пусто — карты в корпусе нет.
    """
    matches = _techcard_matches(store, number, aircraft_type)
    rows: dict[str, tuple[str, int, str, str, str]] = {}
    for row in sorted(matches, key=lambda item: _role_row_key(store, item)):
        document, page = row[0], row[1]
        if document in rows:
            continue
        rows[document] = row
    variants: list[CardVariant] = []
    for document, (doc, page, _code1, _code2, _suffix) in rows.items():
        text = store.page_text(doc, page) or ""
        title = extract_title(text)
        if not title:
            # К-68: номер упомянут в тексте («…согласно технологических
            # карт № 202 разделов…»), но шапки карты на листе нет —
            # названия работы тоже нет. Это не книга с картой, строку
            # не показываем (иначе в списке появится пустая строка).
            continue
        # В карте-числе код раздела печатается сразу под шапкой и в
        # заголовок не входит: срез идёт до «На страницах N...M/…» или
        # до кода ATA-100 в конце (Б6/Ф1.36б).
        range_in_title = _PAGE_RANGE_RE.search(title)
        if range_in_title is not None:
            title = title[:range_in_title.start()].strip()
        code_in_title = _SECTION_CODE_RE.search(title)
        if code_in_title is not None:
            title = title[:code_in_title.start()].strip()
        title = _cut_at_ocr_noise(title)
        variants.append(CardVariant(number=number, title=title,
                                    document=doc, page=page))
    return variants


def _cut_at_ocr_noise(title: str) -> str:
    """К-68: обрезать хвост боковой колонки в наименовании работы.

    Сбоку карты идёт узкая колонка («Работы, выполняемые при
    отклонениях», подписи рамки); OCR вливает её в текст шапки, и после
    настоящего названия появляется мусор вроде «Ш m = С 5 Работы, М a».
    Строка варианта — не цитата, поэтому здесь допустимо срезать хвост,
    но только хвост: срез идёт по ПЕРВОМУ из двух признаков —
    маркер следующей графы листа («Работы,», «Содержание операции»,
    «Трудоемкость», …) или мусорная вставка (короткий блок символов,
    латиница вперемешку с кириллицей, одиночные буквы-«подписи»).

    Настоящее название — сплошной русский текст; всё, что после первого
    признака колонки, отбрасывается. Пусто не становится: если срез
    обнуляет название, возвращается исходная строка.
    """
    cut = len(title)
    for marker in _VARIANT_TITLE_STOPS:
        found = title.find(marker)
        if 0 < found < cut:
            cut = found
    noise = _NOISE_RUN_RE.search(title)
    if noise is not None and 0 < noise.start() < cut:
        cut = noise.start()
    cleaned = title[:cut].strip(" ,;:.-")
    return cleaned or title.strip(" ,;:.-")


#: К-68: с этих слов начинается уже не название, а соседняя графа листа.
_VARIANT_TITLE_STOPS = (
    "Работы,", "Работы ", "Содержание операции", "Конт-", "Трудоемкость",
    "Трудоёмкость", "выполняемые",
)
#: К-68: мусорная вставка боковой колонки: пробел/начало, затем блок из
#: 3+ «не-слов» — латиница, символы, одиночные буквы-подписи рамки.
_NOISE_RUN_RE = re.compile(
    r"(?:^|\s)[\wА-Яа-яЁё]{0,2}\s*[=|‹›<>]"
    r"|\s[A-Za-z]{1,3}(?:\s+[A-Za-zА-ЯЁ]{1,2}\s*[=±])"
    r"|\s[ШЩЦЧ]\s+[A-Za-z]\s*=")


#: К-68: с этих слов начинается уже не название, а соседняя графа листа.
_VARIANT_TITLE_STOPS = (
    "Работы,", "Работы ", "Содержание операции", "Конт-", "Трудоемкость",
    "Трудоёмкость", "выполняемые",
)


def collect_techcard_variants(store: Store, number: str,
                              aircraft_type: str | None = None
                              ) -> tuple[list[CardVariant], bool]:
    """К-68: варианты карты ``number`` и нужен ли уточняющий вопрос.

    Уточнение нужно, когда карта живёт больше чем в одной книге: без
    него ответ молча покажет чужую карту с тем же номером. Один вариант
    (или ни одного) — уточнения не требуется, отвечает обычная карточка.
    """
    variants = card_variants(store, number, aircraft_type)
    return variants, len(variants) > 1


def _similar_numbers(number: str) -> list[str]:
    """К-68: номера-соседи того же объёма — другая карта, не эта.

    Кандидаты — числа, отличающиеся одной цифрой (402↔403, 204↔202):
    именно так выглядят карты, которые OCR путает или которые стоят
    рядом по нумерации. Перестановка цифр (402↔204) сюда не входит:
    это разные числа, а не соседние.
    """
    if not number.isdigit():
        return []
    found: list[str] = []
    digits = list(number)
    for index, char in enumerate(digits):
        for replacement in "0123456789":
            if replacement == char:
                continue
            variant = "".join(digits[:index] + [replacement]
                              + digits[index + 1:])
            if variant.lstrip("0") and variant not in found:
                found.append(variant)
    return found


#: Сколько близких номеров показывается пометкой (не портянкой).
SIMILAR_VARIANT_LIMIT = 3


def similar_card_variants(store: Store, number: str,
                          exact: list[CardVariant],
                          aircraft_type: str | None = None
                          ) -> list[CardVariant]:
    """К-68: карты с близким номером — пометка, а не ответ.

    Близкий номер (другая карта, цифры отличаются) подсказывает, где
    инженеру поискать, если номер прочитан с листа неверно; в основной
    список карт он не попадает и в счёт подтверждённых цитат не идёт.
    Книги, уже показанные настоящими картами, не повторяются.
    """
    if not number.isdigit():
        return []
    taken = {(variant.document) for variant in exact}
    variants: list[CardVariant] = []
    for candidate in _similar_numbers(number):
        for book in card_variants(store, candidate, aircraft_type):
            if book.document in taken:
                continue
            taken.add(book.document)
            variants.append(CardVariant(
                number=candidate, title=book.title,
                document=book.document, page=book.page,
                note=f"похожий номер {candidate}, не эта карта"))
            if len(variants) >= SIMILAR_VARIANT_LIMIT:
                return variants
    return variants


def techcard_variant_rows(store: Store, question: str,
                          aircraft_type: str | None = None
                          ) -> tuple[list[dict], list[dict]]:
    """К-68: строки вариантов карты и пометки близкого номера.

    Вопрос про карту-число (без суффикса) → строка на каждую книгу, где
    карта есть: номер, наименование работы, книга, первый лист. Меньше
    двух книг — строк нет: там отвечает обычная карточка, уточнять
    нечего. Рядом — до :data:`SIMILAR_VARIANT_LIMIT` карт с близким
    номером («похожий номер, не эта карта»). Всё это строки-ссылки для
    показа: в claims и в счёт подтверждённых цитат они не идут.
    """
    parsed = parse_techcard_query(question)
    if parsed is None or aircraft_type is not None:
        return [], []
    base, suffixes = parsed
    if suffixes:
        # К-68: номер с буквой — запрос конкретной карты РТЭ; уточнять
        # нечего, ответ даёт обычная карточка (Ф2.5), как раньше.
        return [], []
    variants = card_variants(store, base)
    if len(variants) < 2:
        return [], [dataclasses.asdict(row)
                    for row in similar_card_variants(store, base, variants)]
    rows = [dataclasses.asdict(row) for row in variants]
    similar = [dataclasses.asdict(row)
               for row in similar_card_variants(store, base, variants)]
    return rows, similar


def _plain_cards(store: Store, number: str, tech_fragments: list
                 ) -> list[TechCard]:
    """Карточки карт-чисел «№ number» (Б6/Ф1.36б), по книге на карточку.

    Лист шапки несёт «Наименование работы: …» и «На страницах
    N...M/…»; листы карточки — весь диапазон [N..M], присутствующий в
    хранилище, с метками «начало карты»/«продолжение» (Ф2.9). Код
    раздела — из правого нижнего угла листа шапки. Диапазона нет —
    единственный найденный лист, не выдумывается.
    """
    cards: list[TechCard] = []
    seen_documents: set[str] = set()
    for fragment in tech_fragments:
        if fragment.document in seen_documents:
            continue
        text = store.page_text(fragment.document, fragment.page) or ""
        if number not in card_number_occurrences(text):
            continue
        seen_documents.add(fragment.document)
        card_range = extract_page_range(text)
        role = fragment.role or ROLE_MANUAL
        if card_range is None:
            entries = [(fragment.document, fragment.page, role)]
        else:
            first, last = card_range
            entries = [(fragment.document, page, role)
                       for page in range(first, last + 1)
                       if store.page_text(fragment.document, page)]
        parts = _sheet_parts(entries)
        sheets = [
            CardSheet(document=document, page=page, role=role_, part=part)
            for (document, page, role_), part in zip(entries, parts)
        ]
        title = extract_title(text)
        # У карты-числа заголовок — до «На страницах N...M/…»: маркер
        # диапазона стоит в той же шапке; дальше идёт угол с кодом.
        range_in_title = _PAGE_RANGE_RE.search(title)
        if range_in_title is not None:
            title = title[:range_in_title.start()].strip()
        cards.append(TechCard(
            number=number,
            title=title,
            labor=extract_labor(text),
            section=extract_section_code(text),
            sheets=sheets))
    return cards
