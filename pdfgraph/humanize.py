# -*- coding: utf-8 -*-
"""Ф2.3: ответ по-человечески — чистка лида и выбор предложений.

Модуль превращает текст листа-лидера в начало ответа:

1. ``clean_page_lines`` — удаляет строки-мусор: короче 25 символов;
   только из цифр/дат/кодов («Стр. 213», «Авг 13/13», «022.10.00»);
   шапки из списка карточки («ПУЛЬТАЦИИ», «К РО», «На страницах»,
   «ГРУЗОПОДЪЕМНОСТЬ»); колонтитулы — первые две строки, совпадающие
   с первыми двумя строками других листов того же документа. ИСКЛЮЧЕНИЯ
   (решение владельца Ф2.3): порог 25 символов не удаляет заголовки —
   строки с нумерацией (``1.1.``, ``2.3.16.``) или начинающиеся с
   «Раздел/Глава/Рис./Табл./Таблица/Приложение» — и короткие строки,
   содержащие значимое слово вопроса.
2. ``select_sentences`` — до трёх предложений с максимальным покрытием
   значимых слов вопроса (те же термины, что в гейтах,
   ``pdfgraph.gates.question_terms``); порядок — как в тексте,
   предложения дословные.
3. ``lead_paragraph`` — точка входа для build_answer: абзац для
   ``Claim.answer_text``; если предложений с покрытием нет — первый
   содержательный абзац очищенного текста (fallback, помечается
   «фрагмент листа» на отображении).

Цитата (Claim.text) не меняется: verify и дословность прежние.
"""

from __future__ import annotations

import difflib
import re
import sqlite3

from pdfgraph.gates import question_terms
from pdfgraph.store import Store
from pdfprepare.normalize import normalize_for_search

#: Порог «не несущей смысла» строки (карточка Ф2.3).
MIN_MEANINGFUL_CHARS = 25
#: Сколько листов документа сэмплируется для поиска колонтитулов.
HEADER_SAMPLE_PAGES = 30
#: Сколько предложений максимум попадает в абзац.
MAX_SENTENCES = 3
#: Заголовочные фразы (карточка Ф2.3); сопоставление без регистра.
#: «ТЕХНОЛОГИЧЕСКАЯ КАРТА» не в списке (решение владельца): это название
#: документа, а не колонтитул.
_HEADER_PHRASES = ("пультации", "к ро", "на страницах",
                   "грузоподъемность", "грузоподъёмность")
#: Начала заголовков, которые порог 25 символов не удаляет.
_HEADING_START_RE = re.compile(
    r"^(\d+(\.\d+)*\.?\s|раздел|глава|рис\.|табл\.|таблица|приложение)",
    re.IGNORECASE)
#: Строка только из цифр, дат, кодов, разделителей.
_DIGITS_ONLY_RE = re.compile(r"^[\d\s.,:;/№()-]+$")
#: Код вида 022.10.00.
_CODE_RE = re.compile(r"\d{2,3}\.\d{2}\.\d{2}")
#: Дата «Авг 13/13».
_DATE_SLASH_RE = re.compile(r"^[а-яё]{3,4}\s+\d{1,2}/\d{1,2}$", re.I)
#: «Стр. 213».
_PAGE_REF_RE = re.compile(r"^стр\.?\s*\d+", re.I)


def _contains_term(haystack: str, term: str) -> bool:
    """Нормализованное вхождение термина (правило Ф1.3а)."""
    return term in normalize_for_search(haystack)
def is_header_line(line: str, question_words: set[str] | None = None
                   ) -> bool:
    """Строка-мусор? Вопросные слова и заголовки спасают строку."""
    stripped = line.strip()
    if not stripped:
        return True
    # Заголовки с нумерацией и «Раздел/Рис./Табл.…» — не мусор.
    if _HEADING_START_RE.match(stripped):
        return False
    # OCR-«гребёнка» и повторы символов — мусор ДАЖЕ если в строке есть
    # слово вопроса: OCR вклеивает мусор и текст в одну строку
    # (урок прогона Ф2.3, «ннннненннн…+150 °С Давление масла…»).
    if re.match(r"(.)\1{4,}", stripped):
        return True
    if len(stripped) >= 10:
        letters = [ch for ch in stripped.lower() if ch.isalpha()]
        if letters:
            most = max(letters.count(ch) for ch in set(letters))
            if most / len(letters) > 0.6:
                return True
    # Значимое слово вопроса в короткой строке — не мусор (подпись
    # к таблице, название параметра; решение владельца Ф2.3).
    if question_words:
        for word in question_words:
            if _contains_term(stripped, word):
                return False
    if _PAGE_REF_RE.match(stripped):
        return True
    if _DATE_SLASH_RE.match(stripped):
        return True
    lowered = stripped.lower()
    if any(phrase in lowered for phrase in _HEADER_PHRASES):
        return True
    if len(stripped) < MIN_MEANINGFUL_CHARS:
        return True
    if _CODE_RE.search(stripped) and _DIGITS_ONLY_RE.search(
            stripped.replace(" ", "")):
        return True
    if _DIGITS_ONLY_RE.match(stripped) and _CODE_RE.search(stripped):
        return True
    return False


def _header_key(lines: list[str]) -> str:
    """Ключ колонтитула: первые две строки листа."""
    return "|".join(line.strip() for line in lines[:2])


#: К-32: сколько первых строк других листов считаются шапкой книги.
#: Замер по РЭ1 кн.2 (23.11.2026): шапка «TB3-117 / РУКОВОДСТВО…» стоит
#: первой-второй строкой, но на отдельных листах её сдвигают OCR-обрывки
#: («2,9 275», «—») — поэтому смотрим три первые строки.
HEADER_TOP_LINES = 3


def _header_line_set(store: Store, document: str, page: int) -> set[str]:
    """К-32: строки шапки книги — по одной строке из первых трёх.

    Возвращает нормализованные строки (`_header_line_key`), а не пары:
    сравнение по паре первых строк пропускало колонтитул, когда OCR
    ставил перед ним обрывки. Пустой набор — данных нет.
    """
    import logging

    logger = logging.getLogger(__name__)
    try:
        rows = store._connection.execute(
            "SELECT text FROM pages WHERE document = ? AND page <> ? "
            "AND TRIM(COALESCE(text, '')) <> '' LIMIT ?",
            (document, page, HEADER_SAMPLE_PAGES)).fetchall()
    except (sqlite3.Error, TypeError, AttributeError) as error:
        logger.warning("header lines unavailable: %s", error)
        return set()
    try:
        rows = list(rows)
    except TypeError as error:
        # Подделки соединения в тестах возвращают Mock, а не курсор:
        # чистка работает без шапки, отсутствие не глушится молча.
        logger.warning("header lines unavailable: %s", error)
        return set()
    counts: dict[str, int] = {}
    for (text,) in rows:
        lines = [line for line in (text or "").splitlines() if line.strip()]
        seen_here: set[str] = set()
        for line in lines[:HEADER_TOP_LINES]:
            key = _header_line_key(line)
            if key and key not in seen_here:
                seen_here.add(key)
                counts[key] = counts.get(key, 0) + 1
    # Повторяющаяся строка — шапка; единичное совпадение может быть
    # случайным совпадением заголовка раздела.
    return {key for key, count in counts.items() if count >= 2}


def _header_line_key(line: str) -> str:
    """Ключ строки шапки: нормализованный текст без пробелов и знаков."""
    stripped = re.sub(r"[^0-9a-zа-яё]+", "", normalize_for_search(line))
    return stripped if len(stripped) >= 3 else ""


def _same_header_line(line_key: str, header_keys: set[str]) -> bool:
    """К-32: строка совпала с шапкой книги — точно или с OCR-искажением.

    Два разных искажения шапки встречаются в базе (замер 23.11.2026):
    «РУНОВОДСТВО ПО ТЕХНИЧЕСНОЯ ЭКСПЛУАТАЦИИ» (похожесть с шапкой 0.92)
    и «PYHOSOLCTBO ПО ТЕХНИЧЕСКОЙ SHKCIIYATALHH» (похожесть всего 0.36 —
    OCR прочитал половину слов латиницей). Поэтому: точное совпадение,
    либо похожесть ≥0.8, либо латиница больше половины букв — тогда
    строка сверяется с шапкой после подстановки латиница→кириллица.
    """
    if not line_key:
        return False
    if line_key in header_keys:
        return True
    if len(line_key) < 12:
        return False
    for header_key in header_keys:
        if abs(len(header_key) - len(line_key)) > 6:
            continue
        if difflib.SequenceMatcher(None, line_key, header_key).ratio() >= 0.8:
            return True
    latin = sum(1 for char in line_key if "a" <= char <= "z")
    if latin * 2 <= len(line_key):
        return False
    # OCR подставил латиницу вместо похожих кириллических букв.
    # Порог 0.6 — середина разрыва (замер 23.11.2026): у двойного
    # искажения шапки после подстановки 0.74, у законных строк листа
    # («НАСОС-РЕГУЛЯТОР - ОПИСАНИЕ И РАБОТА», пункт перечня) — 0.32–0.36.
    restored = line_key.translate(_LATIN_TO_CYRILLIC)
    return any(
        difflib.SequenceMatcher(None, restored, header_key).ratio() >= 0.6
        for header_key in header_keys
    )


#: К-32: латиница, которой OCR заменяет кириллицу в шапке книги.
_LATIN_TO_CYRILLIC = str.maketrans({
    "a": "а", "b": "в", "c": "с", "e": "е", "h": "н", "k": "к", "m": "м",
    "o": "о", "p": "р", "t": "т", "x": "х", "y": "у",
})



def _running_headers(store: Store, document: str, page: int
                     ) -> set[str]:
    """Колонтитулы документа: первые две строки других листов (сэмпл)."""
    import logging

    logger = logging.getLogger(__name__)
    try:
        rows = store._connection.execute(
            "SELECT text FROM pages WHERE document = ? AND page <> ? "
            "AND TRIM(COALESCE(text, '')) <> '' LIMIT ?",
            (document, page, HEADER_SAMPLE_PAGES)).fetchall()
        headers: set[str] = set()
        for (text,) in rows:
            lines = [line for line in (text or "").splitlines()
                     if line.strip()]
            if lines:
                headers.add(_header_key(lines))
        return headers
    except (sqlite3.Error, TypeError, AttributeError) as error:
        # Подделки store в тестах (Mock-connection) — колонтитулы
        # недоступны: чистка работает без них, отсутствие не глушится
        # молча.
        logger.warning("running headers unavailable: %s", error)
        return set()


_DOT_LEADER_RE = re.compile(r"\.{6,}")


def _strip_leaders(line: str) -> str:
    """Точечные лидеры оглавления («........нннннннннннн») → « … ».

    OCR превращает точки-заполнители между параметром и значением в
    цепочки «ннннн…» длиной 10+ из ≤3 уникальных букв без пробелов —
    вырезается и это (урок прогона Ф2.3 на листе 38 РЭ1 кн. 1).
    """
    line = _DOT_LEADER_RE.sub(" ", line)
    result: list[str] = []
    for run in re.findall(r"\S+|\s+", line):
        if len(run) >= 10 and not run.strip().isdigit():
            letters = [ch for ch in run.lower() if ch.isalpha()]
            if letters and len(set(letters)) <= 3:
                continue
        result.append(run)
    return "".join(result)


def clean_page_lines(lines: list[str], header_lines: set[str],
                     question_words: set[str] | None = None,
                     header_line_set: set[str] | None = None
                     ) -> list[str]:
    """Удалить строки-мусор (карточка Ф2.3, п. 1; исключения — см. выше).

    ``header_lines`` — ключи колонтитулов других листов
    (:func:`_header_key` от первых двух строк); срезаются только как пара
    первых строк.

    К-32: ``header_line_set`` — строки шапки книги (нормализованные,
    :func:`_header_line_key`); такая строка вырезается в любом месте
    листа, потому что OCR ставит перед шапкой обрывки («2,9 275», «—») и
    сравнение пары первых строк промахивается. Слово вопроса спасает
    строку (шапка техкарты может нести название работы).
    """
    # Колонтитул — по определению первые две строки листа: если их пара
    # совпала с другими листами, срезаем обе разом.
    if len(lines) >= 2 and _header_key(lines[:2]) in header_lines:
        lines = lines[2:]
    cleaned: list[str] = []
    for raw in lines:
        # OCR-«гребёнка» часто вклеена в НАЧАЛО строки перед полезным
        # текстом: срезаем повторяющийся префикс, а не строку целиком.
        line = re.sub(r"^(.)\1{4,}\s*", "", _strip_leaders(raw.strip()))
        if not line:
            continue
        # К-32: строка шапки книги — не текст ответа (если в ней нет
        # слова вопроса).
        if header_line_set and _same_header_line(_header_line_key(line),
                                                 header_line_set):
            if not (question_words and any(
                    _contains_term(line, word) for word in question_words)):
                continue
        if not is_header_line(line, question_words):
            cleaned.append(line)
    return cleaned


#: Сокращения, после которых точка не завершает предложение (К-2).
#: Порядок важен: «пп» проверяется раньше «п».
_SENTENCE_ABBREVIATIONS = (
    "сер", "рис", "поз", "разд", "табл", "напр", "гост", "ост", "стр",
    "мм", "см", "ту", "им", "ред", "изм", "пп", "п",
)
#: Сокращение с точкой непосредственно перед проверяемой точкой.
_SENTENCE_ABBREV_RE = re.compile(
    r"(?<![A-Za-zА-Яа-яЁё])(?:"
    + "|".join(_SENTENCE_ABBREVIATIONS) + r")$", re.IGNORECASE)
#: Одиночное «т» перед точкой — внутренняя точка «т.д.», «т.п.», «т.е.».
_SENTENCE_CHAIN_RE = re.compile(r"(?<![A-Za-zА-Яа-яЁё])т$", re.IGNORECASE)
#: Продолжение многоточечного сокращения сразу после проверяемой точки.
_SENTENCE_CHAIN_TAIL_RE = re.compile(r"[дпе][.]", re.IGNORECASE)
#: Нумерация в начале строки: «2.», «2.1.1.», «а.».
_SENTENCE_ENUM_RE = re.compile(r"[ \t]*(?:\d+(?:[.]\d+)*|[А-Яа-яЁёA-Za-z])")
#: Окно перед точкой: сокращение и номер пункта короче; срез по всему
#: тексту на каждую точку давал квадратичную стоимость (К-2).
_SENTENCE_WINDOW = 32


def _is_numbering(head: str, whole_start: bool) -> bool:
    """``head`` заканчивается номером пункта, стоящим в начале строки.

    ``whole_start`` — окно начинается с начала текста (тогда начало
    строки — начало окна); иначе начало строки должно быть внутри окна.
    """
    cut = max(head.rfind("\n"), head.rfind("\r"))
    if cut >= 0:
        segment = head[cut + 1:]
    elif whole_start:
        segment = head
    else:
        return False
    return bool(_SENTENCE_ENUM_RE.fullmatch(segment))


def _sentence_break(text: str, dot: int) -> bool:
    """Точка ``dot`` завершает предложение? (К-2)

    Не завершает: точка сокращения («сер.», «рис.», «поз.», «п.», «пп.»,
    «стр.», «разд.», «табл.», «мм.», «см.», «ТУ.», «ГОСТ.», «ОСТ.»,
    «напр.», «им.», «ред.», «изм.»), внутренняя точка «т.д.», «т.п.»,
    «т.е.» и точка нумерации в начале строки («2.», «2.1.1.», «а.»).
    Нумерация — только в начале строки: число внутри строки («указано
    в таблице 4. Далее…») по-прежнему завершает предложение.
    """
    start = max(0, dot - _SENTENCE_WINDOW - 1)
    head = text[start:dot]
    if _SENTENCE_ABBREV_RE.search(head):
        return False
    if _SENTENCE_CHAIN_RE.search(head) and _SENTENCE_CHAIN_TAIL_RE.match(
            text, dot + 1):
        return False
    if _is_numbering(head, start == 0):
        return False
    return True


def _sentences(text: str) -> list[tuple[int, str]]:
    """Предложения с позициями в тексте (разделители . ! ?).

    Границы — с учётом сокращений и нумерации (К-2,
    ``_sentence_break``): «БСПИ-4-2 сер.2, проводит…» — одно предложение.
    """
    result: list[tuple[int, str]] = []
    start = 0
    for match in re.finditer(r"[.!?]", text):
        if text[match.start()] == "." and not _sentence_break(
                text, match.start()):
            continue
        sentence = text[start:match.end()].strip()
        if sentence:
            result.append((start, sentence))
        start = match.end()
    tail = text[start:].strip()
    if tail:
        result.append((start, tail))
    return result


def select_sentences(question: str, text: str, limit: int = MAX_SENTENCES
                     ) -> list[str]:
    """До ``limit`` предложений с максимальным покрытием терминов вопроса.

    Термины — ``pdfgraph.gates.question_terms``; порядок выбранных —
    как в тексте; предложения дословные. Нет совпадений — пустой список.
    """
    terms = question_terms(question)
    if not terms:
        return []
    # Порог: одно совпадение — шум («Температура масла…» при вопросе про
    # давление); для вопроса с одним термином достаточно одного.
    threshold = 1 if len(terms) == 1 else 2
    scored: list[tuple[float, int, str]] = []
    for position, sentence in _sentences(text):
        covered = sum(1 for term in terms
                      if _contains_term(sentence, term))
        if covered >= threshold:
            scored.append((covered / len(terms), position, sentence))
    scored.sort(key=lambda item: (-item[0], item[1]))
    picked = scored[:limit]
    picked.sort(key=lambda item: item[1])
    return [sentence for _score, _position, sentence in picked]


# --- Г1: чёткий ответ и страницы (слой показа; Claim.text не трогается) -----

#: Показ-мусор (Г1 п.2): штампы выгрузки, ГОСТы, номера страниц, даты.
_DISPLAY_JUNK_RES = (
    re.compile(r"\{?\s*Копия документа[^\n]*", re.I),
    re.compile(r"Контрольная копия хранится[^\n]*", re.I),
    re.compile(r"Подлинник хранится[^\n]*", re.I),
    re.compile(r"Распечатал[^\n]*", re.I),
    re.compile(r"Контрольная сумма:?\s*[0-9A-Fa-f{}]+\}?"),
    re.compile(r"\bГОСТ\s*\d+(?:-\d+)*", re.I),
    re.compile(r"\bстр\.?\s*\d+(?:\s*/\s*\d+)?", re.I),
    re.compile(r"\b[А-Яа-яё]{3,8}\s+\d{1,2}/\d{1,2}\b"),
    # Коды систем ATA-100 в шапке («…ВСЕ 072.00.00») — в показ не идут.
    re.compile(r"\b\d{2,3}\.\d{2}\.\d{2}\b"),
)
#: Показ-нормализация единиц (Г1 п.3): OCR-гомоглифы и сноски.
_UNIT_SUBS = (
    # «кгс/см?2» — реальный OCR-вариант л.38 (вопросительный знак + «2»).
    (re.compile(r"кг[сcоo0]/см\??2?", re.I), "кгс/см²"),
    (re.compile(r"(?<=\d)\s*[оo0][сcC]\b", re.I), " °C"),
)
#: Число с единицей (любой параметр) — признак нормы в предложении.
#: Хвостовой класс с «)» пропускает «(3,5±0,5) кгс/см²».
_VALUE_UNIT_RE = re.compile(
    r"\d+(?:[.,]\d+)?\s*[\)\(]?[а-яa-z/²%°?]{1,12}", re.I)
#: Перечень («1. Бензин») — не норма; заголовок раздела («2.3.17.»)
#: отличается двузначностью и перечнем не считается.
_ENUM_RE = re.compile(r"^\d+[.)]\s")
#: Печатная страница в колонтитуле: «Стр. 219/220», «Стр. 9».
_PAGE_MARK_RE = re.compile(r"\bстр\.?\s*(\d+(?:\s*/\s*\d+)?)", re.I)
#: «(изм. от …)» в имени файла — в показ не идёт.
_REVISION_NAME_RE = re.compile(r"\s*\([^)]*изм[^)]*\)", re.I)


def clean_display_text(text: str) -> str:
    """Вырезать не относящееся к показу (Г1 п.2); только отображение.

    Штампы выгрузки, ГОСТы, «стр. N», даты колонтитула, точечные лидеры
    и OCR-«гребёнка». Дословность обязаны держать Claim.text и verify —
    этот текст в проверку не попадает.
    """
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw
        for pattern in _DISPLAY_JUNK_RES:
            line = pattern.sub(" ", line)
        line = re.sub(r"^(.)\1{4,}\s*", "",
                      _strip_leaders(line.strip()))
        line = _DOT_LEADER_RE.sub(" ", line)
        if line.strip():
            lines.append(line.strip())
    return "\n".join(lines)


def _unglue(text: str, question: str) -> str:
    """Склейки слов («Давлениемасла») — разлепить по парам слов вопроса."""
    words = re.findall(r"[а-яё]{4,}", question.lower())
    for first, second in zip(words, words[1:]):
        pattern = re.compile(re.escape(first) + re.escape(second),
                             re.IGNORECASE)

        def _keep_case(match: re.Match[str]) -> str:
            head = first.capitalize() if match.group(0)[0].isupper() else first
            return f"{head} {second}"

        text = pattern.sub(_keep_case, text)
    return text


def display_normalize(text: str, question: str = "") -> str:
    """Показ-нормализация (Г1 п.3): единицы и склейки; только отображение."""
    for pattern, replacement in _UNIT_SUBS:
        text = pattern.sub(replacement, text)
    return _unglue(text, question)


def printed_page_mark(page_text: str) -> str:
    """Печатная страница из колонтитула (Г1 п.4); нет — пустая строка.

    «Стр. 219/220» → «219/220» (разворот показывается как в книге);
    на техкартах колонтитула нет — не выдумывается.
    """
    match = _PAGE_MARK_RE.search(page_text)
    return re.sub(r"\s", "", match.group(1)) if match else ""


def short_document_name(document: str) -> str:
    """Короткое имя документа для показа: без .pdf и «(изм. от …)»."""
    name = re.sub(r"\.pdf$", "", document, flags=re.I)
    name = _REVISION_NAME_RE.sub("", name)
    # «Руководство по технической эксплуатации РТЭ …» → «РТЭ …» (без дубля).
    name = re.sub(r"^Руководство по технической эксплуатации\s+(?!РТЭ)",
                  "РТЭ ", name, flags=re.I)
    name = re.sub(r"^Руководство по технической эксплуатации\s+", "",
                  name, flags=re.I)
    return re.sub(r"\s{2,}", " ", name).strip()


def no_norm_message(neighbors: list[dict] | None, limit: int = 3) -> str:
    """«Нормы на листе не нашёл. Ближайшие листы: …» без портянки (Г1 п.6)."""
    refs = []
    for item in list(neighbors or [])[:limit]:
        ref = f"лист {item.get('page', '?')}"
        if item.get("label"):
            ref += f" ({item['label']})"
        refs.append(ref)
    tail = "; ".join(refs)
    return ("Нормы на листе не нашёл."
            + (f" Ближайшие листы: {tail}." if tail else ""))


def norm_display_items(store: Store, question: str, document: str,
                       page: int) -> list[str]:
    """Пункты показа: предложения норм из валидных окон (Г1 п.1).

    Отбор по смыслу, не по длине: предложение открывает/продолжает пункт,
    если в нём есть число с единицей; пункт открывается предложением со
    стемом параметра/объекта вопроса. «Осиротевшее» число-предложение
    («не более 4,8 кгс/см²» с отрезанным нарезкой началом) приклеивается
    к текущему пункту — это продолжение той же нормы. Перечни («1.
    Бензин») отсекаются. Окна те же, что у канала норм; дедупликация
    контейнером (почти одинаковые обрезки — остаётся длиннейший).
    """
    from pdfgraph.norms import (is_value_question, norm_window_texts,
                                _PARAMETERS, _stem)

    ok, parameter, object_words = is_value_question(question)
    if not ok:
        return []
    parameter_stem = _PARAMETERS.get(parameter, "")
    object_stems = [
        (_stem(normalize_for_search(word))
         if not word.isdigit() and "-" not in word else word)
        for word in object_words
    ]
    stems = ([parameter_stem] if parameter_stem else []) + object_stems

    def _has_term(text: str) -> bool:
        normalized = normalize_for_search(text)
        return any(stem in normalized for stem in stems)

    def _glue(prev: str, nxt: str) -> str:
        """Стык окон: суффикс prev == префикс nxt — склеить без дубля."""
        for k in range(min(len(prev), len(nxt)), 10, -1):
            if prev[-k:].casefold() == nxt[:k].casefold():
                return prev + nxt[k:]
        return prev + " " + nxt

    items: list[str] = []
    buffer: list[str] = []
    for window in norm_window_texts(store, document, page, question):
        cleaned = display_normalize(clean_display_text(window), question)
        for _pos, sentence in _sentences(cleaned):
            text = re.sub(r"\s{2,}", " ", sentence).strip(" ;,")
            if len(text) < 8 or _ENUM_RE.match(text):
                continue
            has_unit = bool(_VALUE_UNIT_RE.search(text))
            has_term = _has_term(text)
            if has_term and has_unit:
                if buffer:
                    items.append(" ".join(buffer))
                buffer = [text]
            elif buffer and has_unit:
                # Продолжение нормы: число с единицей без повторения
                # параметра («не более 4,8 кгс/см²», «+0,25 кгс/см²»).
                buffer[-1] = _glue(buffer[-1], text)
            elif has_term and has_unit:
                items.append(text)
            elif buffer and has_term and not has_unit:
                # Заголовок/продолжение без числа — не норма; буфер
                # сохраняется, чужой раздел в пункт не попадает.
                continue
            elif buffer:
                # Мусор между нормами (гребёнка, «Стр. 9») закрывает пункт.
                items.append(" ".join(buffer))
                buffer = []
    if buffer:
        items.append(" ".join(buffer))

    deduped: list[str] = []
    for text in items:
        text = text.strip(" ;,")
        # Обрезок пункта («масла по прибору…») со строчной — выбрасывается.
        if not text[:1].isupper() and not text[:1].isdigit():
            continue
        key = text.casefold()
        container = next(
            (existing for existing in deduped
             if key in existing.casefold() or existing.casefold() in key),
            None)
        if container is not None:
            if len(text) > len(container):
                deduped[deduped.index(container)] = text
            continue
        deduped.append(text)
    return deduped


# --- Г2: показ объяснительных вопросов --------------------------------------

#: Маркеры объяснительного вопроса (карточка Г2); сопоставление по
#: нормализованному тексту вопроса.
_EXPLAIN_QUESTION_RE = re.compile(
    r"\b(?:для чего|зачем|что делает|что такое|как устроен\w*|назначение)\b")
#: Служебные слова вопроса, не являющиеся объектом интереса (Г2).
_EXPLAIN_SERVICE_WORDS = frozenset((
    "для", "чего", "зачем", "что", "делает", "делают", "такое", "как",
    "устроен", "устроена", "устроено", "нужен", "нужна", "нужны", "нужно",
    "назначение", "это", "чем", "отличается", "каким", "образом", "был",
    "была", "было", "быть", "есть", "зачем-то", "сер", "сер.",
))
#: Тир-1 (карточка Г2в п.3): высший приоритет — «предназначен».
#: Формы единственного числа и причастие («предназначенный»);
#: множественное «предназначены» исключено — в корпусе это признак
#: перечисления каналов/элементов («6 каналов предназначены…»), не
#: назначения объекта вопроса (замер Г2в, л.699 РТЭ кн.7).
_PURPOSE_TIER1_RE = re.compile(r"\bпредназначен(?!ы)", re.I)
#: Тир-2: глаголы работы агрегата (карточка Г2в п.2) и прежние глаголы
#: назначения; проверка в нормализованном предложении (normalize_for_
#: search сводит «ё» к «е» — «выдаёт» ловится основой «выда»).
#: К-55: существительное «измерени» — оборот РТЭ «Для измерения …
#: установлена аппаратура X» (лист 077.20.00, дефект Д7 карточки К54);
#: спаривание с объектом вопроса остаётся обязательным, поэтому
#: частотность слова «измерения» сама по себе не даёт ложный пункт.
_PURPOSE_TIER2_RE = re.compile(
    r"\b(?:служ(?:ит|ат|ил\w*|ащ\w*)|обеспечива\w*|явля\w*|использу\w*|"
    r"включа\w*|применя\w*|провод(?:и|я)\w*|выполня\w*|преобразу\w*|"
    r"регистрир\w*|измеря\w*|измерени\w*|выда(?:е|ю|ва)\w*|формир\w*)\b|"
    r"выполня\w*\s+(?:функци\w*|роль)|относится к")
#: Тир-3 (fallback, Г2в п.3): описание состава «входит в состав» —
#: только если тир-1 и тир-2 на листе пусты.
_PURPOSE_TIER3_RE = re.compile(r"в состав")
#: Перечисления состава (Г2в п.4): объект вопроса ПОСЛЕ маркера в том
#: же предложении — это состав, не назначение; такое вхождение объекта
#: в спаривание с якорем не идёт.
_COMPOSITION_MARK_RE = re.compile(
    r"вход(?:ит|ят)|включа(?:ет|ют)|состоит из")
#: Процедурные признаки (Г2): императивы/инфинитивы осмотра и замены,
#: ссылки на позиции таблицы. Такие предложения в показ не идут, даже
#: если в них есть объект вопроса.
_PROCEDURE_RE = re.compile(
    r"\b(?:снимите|снять|отверните|отвернуть|замените|заменить|"
    r"проверьте|проверить|проверяется|убедитесь|убедиться|установите|"
    r"установить|осмотрите|осмотреть|отсоедините|отсоединить|"
    r"подсоедините|подсоединить|свинтите|свинтить|разъедините|"
    r"разъединить|слейте|слить|заправьте|заправить|включите|включить)\b"
    r"|\bпоз\.", re.I)
#: Табличные обломки (Г2): строки с крепёжными словами — в показ не идут.
_TABLE_ROW_RE = re.compile(
    r"\b(?:болт|шайб\w*|гайк\w*|винт\w*|заклепк\w*|заклёпк\w*|кольцо|"
    r"подшипник\w*|крепеж\w*|крепёж\w*)\b", re.I)
#: Лимиты показа Г2: предложений в пункте и символов на весь показ.
MAX_EXPLAIN_SENTENCES = 4
MAX_EXPLAIN_CHARS = 400


def is_explain_question(question: str) -> bool:
    """Объяснительный вопрос? (карточка Г2).

    Маркеры — «для чего», «зачем», «что делает», «что такое», «как
    устроен», «назначение» — решают сами. Приоритет is_value_question
    здесь не проверяется: стем «как» в _VALUE_MARKER_STEMS ложнополжи-
    тельно ловит «как устроен автопилот»; настоящие вопрос-значения
    («какое давление») маркеров explain не содержат, а порядок диспет-
    чера показа (value → explain) защищает Г1. Процедурные («как
    заменить») маркерами не ловятся — это не explain.
    """
    return bool(_EXPLAIN_QUESTION_RE.search(
        normalize_for_search(question)))


def _question_designators(question: str) -> list[str]:
    """К-37/п.3: обозначения объекта вопроса («ИМ-3А», «ТВ3-117»).

    Обозначение может быть напечатано на листе кириллической «З» или с
    латинскими двойниками («ИМ-ЗА» на л.268 РЭ1 кн.2), поэтому вхождение
    обозначения проверяется тем же признанием, что у гейта обозначений
    (Ф1.5.1, :func:`pdfgraph.gates._designator_in_text`); дословное
    сравнение здесь не работает. Остальные основы объекта сравниваются
    дословно, как раньше.
    """
    from pdfgraph.gates import question_designators

    return question_designators(question)


def _object_designator_in_text(text: str, designator: str) -> bool:
    """К-37/п.3: обозначение вопроса стоит в тексте с учётом двойников.

    Порядок: дословная основа (:func:`_contains_term`) — быстро;
    не нашлась — признание обозначения из гейта (Ф1.26: З→3, латиница →
    кириллица). Строки сравнения — копии, текст листа не меняется.
    """
    if _contains_term(text, designator.lower()):
        return True
    from pdfgraph.gates import _designator_in_text

    return _designator_in_text(text, designator)


def _explain_object_terms(question: str) -> list[str]:
    """Основы объекта вопроса (Г2): обозначения как есть, слова — стемы.

    Служебные слова маркеров и «нужен/назначение» вырезаются: объект
    интереса — «ИМ-47», «автопилот», не «делает». Не более трёх терминов.
    """
    from pdfgraph.norms import _stem

    terms: list[str] = []
    for token in normalize_for_search(question).split():
        if token in _EXPLAIN_SERVICE_WORDS or len(token) < 3:
            continue
        term = token if (token.isdigit() or "-" in token) else _stem(token)
        if term not in terms:
            terms.append(term)
    return terms[:3]


def _purpose_tier(sentence: str) -> int:
    """Тир глагола назначения (карточка Г2в п.3).

    1 — «предназначен» (высший приоритет); 2 — глаголы работы агрегата
    («проводит», «выполняет», «преобразует», «регистрирует», «измеряет»,
    «выдаёт», «формирует», «обеспечивает» и прежние «служит», «является»,
    «используется», «включает», «применяется», «относится к»; К-55 — и
    существительное «измерение»: «Для измерения … установлена …»); 3 —
    «в состав» (fallback состава); 0 — нет.
    """
    normalized = normalize_for_search(sentence)
    if _PURPOSE_TIER1_RE.search(normalized):
        return 1
    if _PURPOSE_TIER2_RE.search(normalized):
        return 2
    if _PURPOSE_TIER3_RE.search(normalized):
        return 3
    return 0


def _object_in_composition(sentence: str, terms: list[str]) -> bool:
    """Объект вопроса стоит в перечислении состава (Г2в п.4).

    True — все вхождения объекта в предложении стоят ПОСЛЕ маркера
    состава («входят», «включают», «состоит из»): это состав, спаривать
    с якорем такое вхождение нельзя. Вхождение объекта ПЕРЕД маркером
    («Блок БВК-777 включает в себя усилитель») — подлежащее, остаётся
    валидным. Объекта в предложении нет — False.
    """
    normalized = normalize_for_search(sentence)
    for term in terms:
        positions = [match.start()
                     for match in re.finditer(re.escape(term), normalized)]
        if not positions:
            continue
        for position in positions:
            if _COMPOSITION_MARK_RE.search(normalized, 0, position) is None:
                return False
        return True
    return False


def _explain_flow_lines(cleaned: str) -> list[str]:
    """Строки потока без табличных обломков и перечней (Г2).

    Строки с крепёжными словами («болт», «шайба», «поз.»), процедуры
    («Снимите…»), перечни и короткие цифровые обломки вырезаются до
    нарезки на предложения — таблица не склеивается с описанием.
    """
    keep: list[str] = []
    for raw in cleaned.splitlines():
        line = raw.strip()
        if not line or len(line) < 12:
            continue
        if _DIGITS_ONLY_RE.match(line):
            continue
        if _ENUM_RE.match(line) or _PROCEDURE_RE.search(line):
            continue
        if _TABLE_ROW_RE.search(line):
            continue
        keep.append(line)
    return keep


def explain_display_items(store: Store, question: str, document: str,
                          page: int,
                          tier: int | None = None
                          ) -> tuple[list[str], bool]:
    """Пункты показа Г2: связки предложений назначения (Г2 п.2, Г2в).

    Якорь — предложение с глаголом назначения; тиры по приоритету
    (карточка Г2в п.3): 1 — «предназначен», 2 — глаголы работы агрегата
    («проводит», «выполняет», «преобразует», «регистрирует», «измеряет»,
    «выдаёт», «формирует», «обеспечивает», «служит», «является»,
    «используется», «включает», «применяется», «относится к»; К-55 — и
    существительное «измерение»), 3 — «в
    состав» (fallback состава). Пункт — до 4 идущих подряд содержатель-
    ных предложения НАЧИНАЯ С ЯКОРЯ: якорь всегда первое предложение
    пункта («предназначен показывать первым»), объект вопроса — в якоре
    или в следующих до 3 предложениях (л.198 РТЭ кн.4: «предназначен» —
    про РТ-12-6, «ИМ-47» — в следующем предложении той же связки).
    Вхождение объекта в перечислении состава («входят», «включают»,
    «состоит из» — Г2в п.4) в спаривание не идёт: это состав, не
    назначение. Процедурные предложения не проходят фильтр даже при
    объекте вопроса. Весь показ ≤ 400 символов. Без связки «глагол +
    объект» ни в одном тире — первый содержательный кусок текста
    (fallback, карточка Г2 п.4). Чистка и нормализация — те же, что в
    Г1. Возвращает ``(items, purpose_found)``.
    """
    text = store.page_text(str(document), int(page))
    cleaned = display_normalize(clean_display_text(text or ""), question)
    flow = re.sub(r"\s{2,}", " ",
                  " ".join(_explain_flow_lines(cleaned))).strip()
    if not flow:
        return [], False
    objects = _explain_object_terms(question)
    designators = _question_designators(question)

    def _on_sheet(sentence: str) -> bool:
        """Объект вопроса в предложении: основы + обозначение с двойниками."""
        if any(_contains_term(sentence, term) for term in objects):
            return True
        return any(_object_designator_in_text(sentence, designator)
                   for designator in designators)

    sentences = _sentences(flow)

    def _content(sentence: str) -> bool:
        return (len(sentence) >= 12 and not _ENUM_RE.match(sentence)
                and not _PROCEDURE_RE.search(sentence))

    flags = [(
        _content(sentence.strip()),
        _purpose_tier(sentence),
        _on_sheet(sentence),
        _object_in_composition(sentence, objects),
    ) for _position, sentence in sentences]

    count = len(sentences)
    # Связки подряд идущих содержательных предложений (разрыв чужим
    # предложением закрывает связку, как буфер в norm_display_items).
    blocks: list[tuple[int, int]] = []
    start = 0
    while start < count:
        if not flags[start][0]:
            start += 1
            continue
        end = start
        while end + 1 < count and flags[end + 1][0]:
            end += 1
        blocks.append((start, end))
        start = end + 1

    def _select_by_tier(tier: int) -> list[str]:
        selected: list[str] = []
        total = 0
        for block_start, block_end in blocks:
            anchors = [k for k in range(block_start, block_end + 1)
                       if flags[k][1] == tier]
            if not anchors:
                continue
            anchor = anchors[0]
            # Валидность вхождения объекта зависит от расстояния до
            # якоря (Г2в п.4): в самом якоре — только вне перечисления
            # состава; в предложении СРАЗУ ПЕРЕД якорем — можно даже из
            # перечисления (антецедент: «В состав БУР входят… БСПИ-4-2
            # сер. 2. / 2, проводит преобразование…» — состав назван, а
            # описание его работы идёт следом); в следующих предложе-
            # ниях — только вне перечисления.
            objects_idx = [
                k for k in range(block_start, block_end + 1) if flags[k][2]
                and ((k == anchor and not flags[k][3])
                     or (k == anchor - 1)
                     or (k != anchor and k != anchor - 1
                         and not flags[k][3]))]
            if not objects_idx:
                continue
            nearest = min(objects_idx, key=lambda k: abs(k - anchor))
            # Окно строится ВПЕРЁД от якоря: якорь — первое предложение
            # пункта, объект — в якоре, антецеденте или далее (≤ 4).
            if abs(nearest - anchor) <= MAX_EXPLAIN_SENTENCES - 1:
                # Пункт кончается на предложении, где назван объект (К-2):
                # следующие предложения описывают уже не объект вопроса
                # («Подключение датчиков…» после «ЗБН-1-3 сер.3.»).
                stop = min(anchor + MAX_EXPLAIN_SENTENCES, block_end + 1)
                for k in range(anchor, stop):
                    if flags[k][2]:
                        stop = k + 1
                        break
                window = [sentences[k][1].strip()
                          for k in range(anchor, stop)]
                candidate = re.sub(r"\s{2,}", " ", " ".join(window)).strip()
                if len(candidate) > MAX_EXPLAIN_CHARS:
                    candidate = (candidate[:MAX_EXPLAIN_CHARS - 1]
                                 .rstrip() + "…")
                if selected and total + len(candidate) > MAX_EXPLAIN_CHARS:
                    break
                selected.append(candidate)
                total += len(candidate)
                if total >= MAX_EXPLAIN_CHARS:
                    break
        return selected

    for select_tier in ((tier,) if tier is not None else (1, 2, 3)):
        items = _select_by_tier(select_tier)
        if items:
            return items, True

    # Fallback (Г2 п.4): ни одной связки назначения — первый
    # содержательный кусок, не весь лист.
    first = next((k for k in range(count)
                  if flags[k][0]
                  and len(sentences[k][1].strip()) >= MIN_MEANINGFUL_CHARS),
                 None)
    if first is None:
        return [], False
    chunk: list[str] = []
    for index in range(first, min(count, first + MAX_EXPLAIN_SENTENCES)):
        if not flags[index][0]:
            break
        chunk.append(sentences[index][1].strip())
    item = re.sub(r"\s{2,}", " ", " ".join(chunk)).strip()
    if not item:
        return [], False
    if len(item) > MAX_EXPLAIN_CHARS:
        item = item[:MAX_EXPLAIN_CHARS - 1].rstrip() + "…"
    return [item], False


def no_description_message(neighbors: list[dict] | None,
                           limit: int = 3) -> str:
    """«На этом листе описание не нашёл. Ближайшие листы: …» (Г2 п.5)."""
    refs = []
    for item in list(neighbors or [])[:limit]:
        ref = f"лист {item.get('page', '?')}"
        if item.get("label"):
            ref += f" ({item['label']})"
        refs.append(ref)
    tail = "; ".join(refs)
    return ("На этом листе описание не нашёл."
            + (f" Ближайшие листы: {tail}." if tail else ""))


def _claim_quote_for(answer, fragment_index: int) -> str:
    """Дословный текст цитаты, подтверждающей фрагмент (Claim.evidence)."""
    for claim in answer.claims:
        if fragment_index in (claim.evidence or []):
            return claim.text
    return ""


def explain_display(store: Store, answer) -> dict | None:
    """Словарь показа Г2 для объяснительных вопросов; None — не explain.

    Ключи как у Г1 (items/source/source_url/quote) плюс ``note``:
    пометка fallback («Точного описания назначения на листе не нашёл.
    Вот что там есть:») или честная фраза при пустом листе (Г2 п.5).
    Лидер приоритетен; если на нём связки назначения нет, слой показа
    берёт назначение с другого фрагмента топ-5 — с того же листа и его
    цитатой (ранжирование и поиск не затронуты; цитата того же листа,
    что пункты показа — честность источника). Claim.text дословный.
    """
    from urllib.parse import quote as url_quote

    if answer.refusal or not answer.fragments:
        return None
    if not is_explain_question(answer.question):
        return None
    # Сквозной приоритет тира поверх порядка фрагментов (Г2в п.3):
    # «предназначен» на дальнем фрагменте перебивает «выполняет» на
    # ближнем техкарте-листе.
    chosen: tuple[int, object, list[str]] | None = None
    for tier in (1, 2, 3):
        for index, fragment in enumerate(answer.fragments[:5]):
            items, purpose_found = explain_display_items(
                store, answer.question, fragment.document, fragment.page,
                tier=tier)
            if purpose_found and items:
                chosen = (index, fragment, items)
                break
        if chosen is not None:
            break
    if chosen is not None:
        index, fragment, items = chosen
        quote = _claim_quote_for(answer, index)
        note = ""
    else:
        fragment = answer.fragments[0]
        items, _found = explain_display_items(
            store, answer.question, fragment.document, fragment.page)
        quote = answer.claims[0].text if answer.claims else ""
        note = ("Точного описания назначения на листе не нашёл. "
                "Вот что там есть:") if items else \
            no_description_message(getattr(answer, "neighbors", []))
    page_text = store.page_text(str(fragment.document), int(fragment.page))
    mark = printed_page_mark(page_text)
    source = (f"Источник: {short_document_name(fragment.document)}, "
              f"лист {fragment.page}")
    if mark:
        source += f" (по книге стр. {mark})"
    display = {
        "items": items,
        "note": note,
        "source": source,
        "source_url": f"/doc/{url_quote(fragment.document)}"
                      f"/page/{fragment.page}",
        "quote": quote,
        "page_mark": mark,
    }
    # К-3: числа, единицы и обозначения пунктов сверяются с дословным
    # доказательством (Claim.text, цитата, текст листа); пункт с
    # неподтверждённым элементом не показывается, причина — в лог.
    return _verified_display(store, answer, display, page_text)


def _verified_display(store: Store, answer, display: dict,
                      page_text: str) -> dict | None:
    """К-3: показ после сверки чисел и обозначений с доказательством.

    Пул листа — показываемый лист и листы доказательств всех пунктов
    ответа: человеческий абзац строится по листу своего пункта, а показ
    объяснительного вопроса может стоять на другом фрагменте.
    """
    from pdfgraph.verify import verify_display

    sheets = [page_text or ""]
    seen: set[tuple[str, int]] = set()
    for claim in answer.claims:
        for index in getattr(claim, "evidence", None) or []:
            if not 0 <= index < len(answer.fragments):
                continue
            fragment = answer.fragments[index]
            key = (str(fragment.document), int(fragment.page))
            if key in seen:
                continue
            seen.add(key)
            sheets.append(store.page_text(fragment.document, fragment.page))
    paragraph = ((getattr(answer.claims[0], "answer_text", "") or "")
                 if answer.claims else "")
    filtered, _checks = verify_display(paragraph, display, answer.claims,
                                       "\n".join(sheet for sheet in sheets
                                                 if sheet))
    return filtered


def value_display(store: Store, answer) -> dict | None:
    """Словарь показа Г1 для вопрос-значений; None — не вопрос-значение.

    Ключи: ``items`` — пункты норм (чистка и нормализация только для
    показа); ``source`` — строка с двумя нумерациями (лист базы + печатная
    страница из колонтитула, если есть); ``source_url`` — роут веб-листа;
    ``quote`` — ДОСЛОВНЫЙ ``Claim.text`` (verify не затрагивается).
    """
    from urllib.parse import quote as url_quote

    from pdfgraph.norms import is_value_question

    if answer.refusal or not answer.fragments:
        return None
    ok, _parameter, _objects = is_value_question(answer.question)
    if not ok:
        return None
    fragment = answer.fragments[0]
    items = norm_display_items(store, answer.question, fragment.document,
                               fragment.page)
    page_text = store.page_text(fragment.document, fragment.page)
    mark = printed_page_mark(page_text)
    source = (f"Источник: {short_document_name(fragment.document)}, "
              f"лист {fragment.page}")
    if mark:
        source += f" (по книге стр. {mark})"
    display = {
        "items": items,
        "source": source,
        "source_url": f"/doc/{url_quote(fragment.document)}"
                      f"/page/{fragment.page}",
        "quote": answer.claims[0].text if answer.claims else "",
        "page_mark": mark,
    }
    # К-34: норма записана подписью таблицы («Давление масла в редукторе,
    # кгс/см²:» — числа ниже подписи), и пунктов показа на листе нет.
    # Строка подписи дословная, из того же листа; она идёт отметкой и тем
    # самым отменяет «Нормы на листе не нашёл» — подпись на листе есть.
    hint = getattr(answer, "param_norm_hint", "")
    if hint and not items:
        display["note"] = f"{hint} — норма ниже подписи"
    # К-3: числа, единицы и обозначения пунктов сверяются с дословным
    # доказательством (Claim.text, цитата, текст листа); пункт с
    # неподтверждённым элементом не показывается, причина — в лог.
    return _verified_display(store, answer, display, page_text)


def lead_paragraph(store: Store, question: str,
                   fragment) -> tuple[str, bool]:
    """Абзац для Claim.answer_text; (текст, fallback-флаг).

    Fallback: предложений с покрытием нет — первый содержательный
    абзац очищенного текста (на отображении помечается «фрагмент
    листа»). Текст листа читается store.page_text — дословный.
    """
    text = store.page_text(str(fragment.document), int(fragment.page))
    lines = [line for line in text.splitlines() if line.strip()]
    headers = _running_headers(store, str(fragment.document),
                               int(fragment.page))
    # К-32: строки шапки книги — вырезаются в любом месте листа, иначе
    # «РУКОВОДСТВО ПО ТЕХНИЧЕСКОЙ ЭКСПЛУАТАЦИИ» открывает абзац.
    header_line_set = _header_line_set(store, str(fragment.document),
                                       int(fragment.page))
    terms = set(question_terms(question))
    cleaned = clean_page_lines(lines, headers, question_words=terms,
                               header_line_set=header_line_set)
    cleaned_text = "\n".join(cleaned)
    sentences = select_sentences(question, cleaned_text)
    if sentences:
        return " ".join(sentences), False
    # Fallback: первый содержательный абзац (куски до пустой строки).
    for block in re.split(r"\n\s*\n", cleaned_text):
        block = block.strip()
        if len(block) >= MIN_MEANINGFUL_CHARS:
            return block, True
    return (cleaned_text.strip()[:500], True) if cleaned_text else ("", True)
