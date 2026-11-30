# -*- coding: utf-8 -*-
"""Ф1.24: канал норм — лист со значением, а не с описанием.

Эталон проигрывает листам, где «масло» повторяется много раз, но
числа-нормы нет. Канал ищет листы, где рядом с параметром стоит число
с единицей и нормативная конструкция. Кандидаты — prefix-AND по основам
параметра и объекта (:func:`pdfgraph.query._fts_prefix_expr`); точность
даёт не FTS, а проверка окна в Python: (а) объект в окне, (б) число с
совместимой единицей (словарь единиц по параметру, с OCR-вариантами
«кгс/см?»), (в) нормативная конструкция («не менее», «не более»,
«допускается», «в пределах», диапазон, «±»; с Ф1.31 — «минимально/
максимально/предельно допустимая», «допустимый», «должна быть»,
«равна», «составляет»), (г) нет процедурных маркеров («отвернуть»,
«проверьте») в том же окне — маркер в другом месте страницы не мешает.

Границы: ``pages.text`` и цитаты не меняются — сниппет фрагмента
дословный срез ``pages.text`` вокруг первого вхождения параметра
(канал — сигнал ранжирования; окно валидации считается по очищенному
нормализованному тексту, координаты которого могут отличаться от
исходника). Выключатель ``PDFGRAPH_NORMS`` — по умолчанию включён
(рабочая конфигурация; решение Б9, 11.11.2026).
"""

from __future__ import annotations

import logging
import os
import re

from pdfgraph.query import Fragment
from pdfgraph.store import Store
from pdfgraph.textclean import clean_search_text
from pdfprepare.normalize import normalize_for_search

#: Выключатель; читается при каждом вызове, без кэша. По умолчанию
#: (переменная не задана) канал ВКЛЮЧЁН — рабочая конфигурация (Б9).
NORMS_ENV = "PDFGRAPH_NORMS"
#: Явное выключение (после strip + casefold); пустая строка и мусор —
#: включение: выключенный канал даёт ложный ответ с зелёной проверкой
#: цитат, что дороже любой опечатки в значении.
_OFF_VALUES = {"0", "false", "off", "no"}

#: Вес канала норм в RRF-слиянии (карточка Ф1.24): не множитель к
#: ``Fragment.score`` — скор фрагмента используется гейтами.
NORMS_WEIGHT = 2.0

#: Параметры вопроса: имя → основа для поиска в вопросе и на листе.
_PARAMETERS: dict[str, str] = {
    "давление": "давлен",
    "температура": "температур",
    "расход": "расход",
    "время": "врем",
    "ресурс": "ресурс",
    "момент": "момент",
    "зазор": "зазор",
    "частота": "частот",
    "напряжение": "напряжен",
    # Ф1.26: живой вопрос по щёткам МВ-1200 (Регламент ч.2, лист 141).
    "высота": "высот",
    "износ": "износ",
    "толщина": "толщин",
    "натяг": "натяг",
    # Ф1.29: геометрические параметры вопроса-значения («какой
    # минимальный размер щётки на МВ-1200»).
    "размер": "размер",
    "величина": "величин",
    "длина": "длин",
    "диаметр": "диаметр",
    "сечение": "сечен",
}

#: Единицы по параметру (regex по нормализованному тексту листа),
#: включая OCR-варианты («кгс/см?» — распознанный ²).
_UNITS: dict[str, str] = {
    "давлен": r"кгс\s*/\s*см\s*[2²?]|кго\s*/\s*см|кге\s*/\s*см|кгс|мпа|кпа|мм\s*рт",
    "температур": r"°\s*[сс]|град",
    "расход": r"л\s*/\s*ч|г\s*/\s*ч",
    "врем": r"\bмин\b|\bсек\b|\bс\b|\bч\b|\bчас\b",
    "ресурс": r"\bч\b|\bчас\b|\bцикл",
    "момент": r"кгс\s*·?\s*м|н\s*·?\s*м",
    "зазор": r"\bмм\b|\bсм\b|\bмкм\b",
    "частот": r"%|об/мин|гц|герц",
    "напряжен": r"\bв\b|\bвольт\b|\bкв\b",
    # Ф1.26: линейные износы/зазоры/натяги — мм и мкм.
    "высот": r"\bмм\b|\bмкм\b|\bсм\b",
    "износ": r"\bмм\b|\bмкм\b|\bсм\b",
    "толщин": r"\bмм\b|\bмкм\b|\bсм\b",
    "натяг": r"\bмм\b|\bмкм\b",
    # Ф1.29: те же линейные единицы для геометрических параметров.
    "размер": r"\bмм\b|\bмкм\b|\bсм\b",
    "величин": r"\bмм\b|\bмкм\b|\bсм\b",
    "длин": r"\bмм\b|\bмкм\b|\bсм\b",
    "диаметр": r"\bмм\b|\bмкм\b|\bсм\b",
    "сечен": r"\bмм\b|\bмкм\b|\bмм2\b|\bсм2\b",
}
#: Общие единицы — для вопросов без параметра из словаря.
_COMMON_UNITS = r"\bмм\b|\bсм\b|\bм\b|\bкг\b|\bг\b|\bл\b|\bч\b|\bс\b|\bмин\b"

#: Маркеры значения семейства «как» — только целые токены (К-65):
#: прежний префикс «как» ловил «каких» («в каких случаях…») и
#: одиночное «как» («как снять ПЗУ») — оба не вопросы-значения.
_VALUE_MARKER_TOKENS = ("какой", "какое", "какие", "какая", "каким",
                        "каков", "какова", "каково", "каковы")
#: Маркеры значения по префиксу стема токена вопроса (стем «предел»
#: держит «в каких пределах»).
_VALUE_MARKER_STEMS = ("скольк", "минимал", "максимал", "предел")

#: К-65: обозначение в исходном вопросе — 2+ заглавных букв/цифр с
#: дефисами («ПЗУ», «МВ-1200»); после нормализации регистр теряется,
#: поэтому множество собирается из исходной строки.
_DESIGNATOR_RE = re.compile(
    r"[А-ЯЁA-Z]{2,}[А-ЯЁA-Z0-9]*(?:-[А-ЯЁA-Z0-9]+)*")
#: Пунктуация, срезаемая с краёв токена перед сверкой («ПЗУ?» → «пзу»).
_DESIGNATOR_STRIP = ".,?!;:()[]\"«»"

#: К-38: слово нормы с зависимым словом — тоже вопрос о значении.
#: Живой вопрос владельца 25.11.2026 «Момент затяжки лап редуктора ВР-14»:
#: маркера значения нет, поэтому правило «лидер — лист со значением»
#: (Ф1.29) и строка нормы (К-37.1) молчали, и ответ начинался с нормы
#: болтов подкосов. Слово нормы называет предмет вопроса, а не действие:
#: «момент затяжки», «давление масла», «высота щёток». Одиночное слово
#: параметра («расскажи про давление») маркером не считается — о норме
#: не спрашивают. Пары — (параметр, основа зависимого слова).
_NORM_PHRASES: tuple[tuple[str, str], ...] = (
    ("момент", "затяжк"),
    ("давление", "масл"),
    ("давление", "воздух"),
    ("давление", "топлив"),
    ("давление", "гидросистем"),
    ("температура", "масл"),
    ("температура", "головк"),
    ("температура", "выхлопн"),
    ("высота", "щет"),
    ("износ", "щет"),
    ("зазор", "подшипник"),
    ("натяг", "подшипник"),
    ("ресурс", "подшипник"),
)

#: К-38: формулировки про измерительный прибор — это не вопрос о норме
#: (ловушки набора К-37: «шкала имеет риски», «тарированный ключ»). Вопрос
#: о значении по слову нормы в таких случаях не включается.
_TOOL_RE = re.compile(
    r"тарированн\w*|шкал\w*|рисок|цен[аы]\s+деления|деление"
    r"|предел\w*\s+измерени|измерительн\w*|манометр\w*|индикатор\w*")

#: Процедурное намерение в вопросе — канал не срабатывает.
_PROCEDURAL_RE = re.compile(
    r"\bкак\b[^.]*\b(?:регулир|замен|провер|выполн|запуск|настрой)"
    r"|\bпорядок\b|\bрегулировк|\bпроверк")

#: Служебные слова вопроса (стоп-лист, карточка Ф1.23б).
_STOPWORDS = ("что", "как", "какой", "какое", "какие", "где", "почему",
              "при", "для", "на", "в", "и", "не", "ли", "же", "сколько",
              "о", "об", "из", "за", "до", "по", "каков", "какова",
              "минимальное", "максимальное", "минимальный",
              "максимальный", "пределах", "пределы", "должно", "быть")

#: Нормативная конструкция в окне. Ф1.31: добавлены формулировки
#: «минимально/максимально/предельно допустимая», «допустимый»,
#: «должна/должен быть», «равна/равен/равно», «составляет» — на реальном
#: листе 64 РТЭ кн.3 норма записана как «Минимально допустимая высота
#: щеток равна 13,5 мм», и прежний регэксп окно не признавал.
_NORM_RE = re.compile(
    r"не\s+менее|не\s+более|допускается|в\s+пределах|номинал|±"
    r"|минимально\s+допустим\w*|максимально\s+допустим\w*"
    r"|предельно\s+допустим\w*|допустим\w*"
    r"|должн\w*\s+быть|равн[аое]|равен|составля\w*"
    r"|\d+(?:[.,]\d+)?\s*(?:до|…|\.\.)\s*\d")

#: Процедурные маркеры ВНУТРИ окна — окно отбрасывается.
_PROC_WINDOW_RE = re.compile(
    r"отвернут|завернут|проверьте|выполните|запустите|регулир|снимите")

#: Число рядом с единицей (<=3 символов между).
_NUMBER_BEFORE = r"\d+(?:[.,]\d+)?\s{0,3}"

#: Окно валидации: символов назад/вперёд от вхождения параметра.
WINDOW_BACK = 40
WINDOW_FORWARD = 200
#: Доп.symbols вперёд для проверки объекта («или рядом»).
WINDOW_OBJECT_EXT = 40

#: Логика скора: 1.0 за первое валидное окно + 0.1 за каждое
#: дополнительное, кап 1.5.
SCORE_STEP = 0.1
SCORE_CAP = 1.5

logger = logging.getLogger(__name__)


def effective_norms_enabled() -> bool:
    """Выключатель Б9: включён по умолчанию (рабочая конфигурация).

    Выключается только явным ``PDFGRAPH_NORMS`` = «0»/«false»/«off»/«no»
    (без учёта регистра и пробелов); пустая строка и любое другое
    значение — включение.
    """
    raw = os.environ.get(NORMS_ENV, "").strip().casefold()
    return raw not in _OFF_VALUES


def _stem(word: str) -> str:
    """Основа слова: срезать конечные гласные (а, е, и, о, у, ы, э, ю, я).

    Детерминированно и идемпотентно; согласные окончания не трогаются
    («запусков» остаётся «запусков»). Приём Ф1.23б.
    """
    return word.rstrip("аеиоыэуюя")


def _unit_regex(parameter_stem: str) -> str:
    """Regex единицы: по параметру, иначе общий словарь."""
    return _UNITS.get(parameter_stem, _COMMON_UNITS)


def _norm_phrase_parameter(tokens: list[str]) -> str:
    """К-38: слово нормы с зависимым словом в вопросе → параметр.

    Возвращает имя параметра из :data:`_PARAMETERS` («момент»), если в
    вопросе стоят подряд (или через одно слово) параметр и его зависимое
    слово из :data:`_NORM_PHRASES`; иначе пустую строку. Формулировки про
    измерительный прибор (:data:`_TOOL_RE`) не засчитываются — это вопрос
    о приборе, а не о норме.
    """
    for index, token in enumerate(tokens[:-1]):
        for name, stem in _PARAMETERS.items():
            if not token.startswith(stem):
                continue
            for tail_index in (index + 1, index + 2):
                if tail_index >= len(tokens):
                    continue
                tail = tokens[tail_index]
                if any(owner == name and tail.startswith(dep)
                       for owner, dep in _NORM_PHRASES):
                    return name
    return ""


def _is_value_marker(token: str) -> bool:
    """Токен вопроса — маркер значения (целый токен или префикс стема)."""
    return (token in _VALUE_MARKER_TOKENS
            or token.startswith(_VALUE_MARKER_STEMS))


def _question_designators(question: str) -> set[str]:
    """Обозначения в исходном вопросе («ПЗУ», «МВ-1200»), в нижнем
    регистре — для сверки с нормализованными токенами (К-65)."""
    result: set[str] = set()
    for raw in question.split():
        cleaned = raw.strip(".,?!;:()[]\"«»")
        if _DESIGNATOR_RE.fullmatch(cleaned):
            result.add(cleaned.lower().replace("ё", "е"))
    return result


def is_value_question(question: str) -> tuple[bool, str, list[str]]:
    """Вопрос-значение? → (да/нет, параметр, основы объектов).

    Маркеры значения — целые токены «какой/какие/каков…» (К-65; прежний
    префикс «как» ловил «каких» и одиночное «как») и префиксы стем
    «скольк», «минимал», «максимал», «предел» («в каких пределах»).
    К-38: слово нормы с зависимым словом («момент затяжки»,
    «давление масла») — тоже маркер значения; формулировки про
    измерительный прибор — нет. Процедурное намерение («как регулировать»,
    «порядок проверки», «как заменить», «как проверить») отключает канал.
    Параметр — существительное из словаря :data:`_PARAMETERS`; объекты —
    основы остальных значимых слов (минус служебные и параметр);
    обозначение из 2+ заглавных в исходном вопросе («ПЗУ») сохраняется
    даже короче 4 знаков (К-65).
    """
    normalized = normalize_for_search(question)
    if _PROCEDURAL_RE.search(normalized):
        return False, "", []
    # К-38: вопрос про измерительный прибор — не вопрос о норме, даже если
    # маркер значения в нём есть («какой тарированный ключ…», «предел
    # измерения»). Ловушки набора К-37 на листах про шкалу и ключ.
    if _TOOL_RE.search(normalized):
        return False, "", []
    tokens = normalized.split()
    marker = any(_is_value_marker(token) for token in tokens)
    if not marker:
        # К-38: слово нормы вместо маркера («момент затяжки», «давление
        # масла»); одиночное слово параметра — по-прежнему не вопрос о
        # значении.
        if not _norm_phrase_parameter(tokens):
            return False, "", []
    parameter = ""
    parameter_stem = ""
    objects: list[str] = []
    designators = _question_designators(question)
    for token in tokens:
        cleaned = token.strip(_DESIGNATOR_STRIP)
        if len(cleaned) < 4:
            # К-65: короткое обозначение («пзу») — предмет вопроса,
            # не выбрасывать.
            if cleaned in designators:
                objects.append(cleaned)
            continue
        if _is_value_marker(cleaned):
            continue
        if cleaned in _STOPWORDS:
            continue
        if parameter == "":
            for name, stem in _PARAMETERS.items():
                if cleaned.startswith(stem):
                    parameter = name
                    parameter_stem = stem
                    break
            if parameter:
                continue
        if cleaned.isdigit() or "-" in cleaned:
            objects.append(cleaned)        # обозначение — как есть
            continue
        objects.append(_stem(cleaned))
    return True, parameter, objects[:2]


def _valid_windows(text_norm: str, anchor_stem: str,
                   object_stems: list[str], parameter_stem: str) -> int:
    """Число валидных окон вокруг вхождений ``anchor_stem``.

    Каждое вхождение даёт окно [pos-40, pos+200] (объект проверяется
    в окне, расширенном на +40 вперёд — «или рядом»).
    """
    if not anchor_stem:
        return 0
    unit_re = re.compile(_NUMBER_BEFORE + "(" + _unit_regex(parameter_stem)
                         + ")")
    procedural_spans = [(match.start(), match.end())
                        for match in _PROC_WINDOW_RE.finditer(text_norm)]
    valid = 0
    for match in re.finditer(re.escape(anchor_stem), text_norm):
        start = max(0, match.start() - WINDOW_BACK)
        end = match.end() + WINDOW_FORWARD
        window = text_norm[start:end]
        window_ext = text_norm[start:end + WINDOW_OBJECT_EXT]
        # (а) объект в окне или рядом
        if object_stems and not any(stem in window_ext
                                    for stem in object_stems):
            continue
        # (б) число с совместимой единицей
        if not unit_re.search(window):
            continue
        # (в) нормативная конструкция
        if not _NORM_RE.search(window):
            continue
        # (г) процедурный маркер ВНУТРИ окна — окно отбрасывается;
        # маркер в другом месте страницы не мешает
        if any(p_start < end and p_end > start
               for p_start, p_end in procedural_spans):
            continue
        valid += 1
    return valid


def norm_candidates(store: Store, question: str, parameter: str,
                    object_words: list[str], limit: int,
                    aircraft_type: str | None = None,
                    ) -> list[tuple[str, int, float]]:
    """Кандидаты канала: (document, page, score), скор ↓, до ``limit``.

    FTS: prefix-AND по основам параметра и объектов (не OR — канал
    валидирует окна сам). Для каждого листа-кандидата окно валидации
    считается по нормализованному очищенному тексту на лету (та же
    чистка, что у индекса). Лист засчитывается при хотя бы одном
    валидном окне; скор = 1.0 + 0.1 за каждое дополнительное (кап 1.5).
    """
    from pdfgraph.query import _fts_prefix_expr

    parameter_stem = _PARAMETERS.get(parameter, "")
    # Основа объекта — после normalize_for_search (ё→е и пр.):
    # «щёток» и «щеток» — одна основа «щет».
    object_stems = [
        (_stem(normalize_for_search(word))
         if not word.isdigit() and "-" not in word else word)
        for word in object_words
    ]
    anchor_stems = ([parameter_stem] if parameter_stem
                    else object_stems[:1])
    if not anchor_stems or not anchor_stems[0]:
        return []
    stems = ([parameter_stem] if parameter_stem else []) + object_stems[:2]
    if not stems:
        stems = anchor_stems
    fetch = 200
    rows = store.search_pages(_fts_prefix_expr(stems, " AND "),
                              aircraft_type, fetch)
    if not rows:
        return []
    scores: list[tuple[str, int, float]] = []
    for document, page, *_rest in rows:
        text = store.page_text(document, page)
        if not text:
            continue
        text_norm = normalize_for_search(clean_search_text(text))
        valid = 0
        for stem in anchor_stems:
            valid += _valid_windows(text_norm, stem, object_stems,
                                    parameter_stem)
        if valid:
            score = min(SCORE_CAP, 1.0 + SCORE_STEP * (valid - 1))
            scores.append((document, page, score))
    scores.sort(key=lambda item: -item[2])
    return scores[:max(limit, 0)]


def norm_window_texts(store: Store, document: str, page: int,
                      question: str) -> list[str]:
    """Валидные окна нормы на листе — вырезки для показа (Г1).

    Ровно тот же расчёт, что у канала (``_valid_windows`` по
    ``normalize_for_search(clean_search_text(text))``: объект в окне,
    число с единицей, нормативная конструкция, процедурный маркер внутри
    окна отбрасывает) — те же четыре окна на л.38. Вырезка делается из
    ОЧИЩЕННОГО текста (``clean_search_text``) — показ не обязан быть
    дословным, дословность держит свёрнутая цитата (``Claim.text``).
    Колонтитул («Стр. 9 Нояб 15/18») окном нормы не считается — у него
    нет единицы и нормативной конструкции.
    """
    ok, parameter, object_words = is_value_question(question)
    if not ok:
        return []
    parameter_stem = _PARAMETERS.get(parameter, "")
    object_stems = [
        (_stem(normalize_for_search(word))
         if not word.isdigit() and "-" not in word else word)
        for word in object_words
    ]
    anchor_stem = parameter_stem or (object_stems[0] if object_stems else "")
    if not anchor_stem:
        return []
    text = store.page_text(document, page)
    if not text:
        return []
    cleaned = clean_search_text(text)
    text_norm = normalize_for_search(cleaned)
    unit_re = re.compile(_NUMBER_BEFORE + "(" + _unit_regex(parameter_stem)
                         + ")")
    procedural_spans = [(match.start(), match.end())
                        for match in _PROC_WINDOW_RE.finditer(text_norm)]
    windows: list[str] = []
    for match in re.finditer(re.escape(anchor_stem), text_norm):
        start = max(0, match.start() - WINDOW_BACK)
        end = min(match.end() + WINDOW_FORWARD, len(text_norm))
        window = text_norm[start:end]
        window_ext = text_norm[start:min(end + WINDOW_OBJECT_EXT,
                                          len(text_norm))]
        if object_stems and not any(stem in window_ext
                                    for stem in object_stems):
            continue
        if not unit_re.search(window):
            continue
        if not _NORM_RE.search(window):
            continue
        if any(p_start < end and p_end > start
               for p_start, p_end in procedural_spans):
            continue
        windows.append(cleaned[start:end])
    return windows


def norm_search_fragments(store: Store, question: str, limit: int,
                          aircraft_type: str | None = None,
                          ) -> list[Fragment]:
    """Фрагменты канала норм (для RRF-слияния); фрагменты как обычный
    поиск (kind="text"), ``Fragment.score`` — скор канала (вес 2.0
    применяется в слиянии через ``ranking_weights``, не здесь)."""
    ok, parameter, objects = is_value_question(question)
    if not ok:
        return []
    candidates = norm_candidates(store, question, parameter, objects,
                                 limit, aircraft_type)
    parameter_stem = _PARAMETERS.get(parameter, "")
    fragments: list[Fragment] = []
    for document, page, score in candidates:
        text = store.page_text(document, page)
        if not text:
            continue
        # Сниппет — дословный срез исходника вокруг первого вхождения
        # основы параметра (канал — сигнал ранжирования; окно валидации
        # считается по нормализованному тексту и в сниппет не переносится).
        anchor = parameter_stem or (objects[0] if objects else "")
        match = re.search(re.escape(anchor), normalize_for_search(text)) \
            if anchor else None
        if match:
            start = max(0, match.start() - 60)
            snippet = text[start:start + 220]
            char_start = start
            char_end = start + len(snippet)
        else:
            snippet = text[:200]
            char_start, char_end = 0, len(snippet)
        system_code, subsystem_code = "", ""
        row = store._connection.execute(
            "SELECT system_code, subsystem_code FROM pages "
            "WHERE document = ? AND page = ?",
            (document, page)).fetchone()
        if row:
            system_code, subsystem_code = row[0], row[1]
        fragments.append(Fragment(
            document=document, page=page,
            system_code=system_code, subsystem_code=subsystem_code,
            snippet=snippet, char_start=char_start, char_end=char_end,
            score=score, kind="text",
        ))
    return fragments
