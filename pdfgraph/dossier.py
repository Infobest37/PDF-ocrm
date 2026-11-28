"""К-53: дословный фрагмент о том же объекте — отбор по объекту и проверка.

Модуль отвечает на один вопрос: какое место листа является ответом на
вопрос инженера. Он не строит ответ и не переписывает текст: возвращает
дословный срез исходного ``pages.text`` (со знаком разрыва строки, как в
скане) и номер пункта, под которым срез стоит. Вставку среза в
``Claim.text`` делает :mod:`pdfgraph.answer`, поэтому цитата проходит
:func:`pdfgraph.verify.verify_citations` без изменений, а ``pages.text``
не перезаписывается.

Правила (без списков под конкретные вопросы и номера листов):

1. **Объект вопроса.** Объект — группа существительного, которая стоит
   рядом с вопросительным словом, а не глаголом; слова-признаки (назначение,
   устройство, давление, …) объектом не считаются. Слова с окончанием
   прилагательного («выхлопное», «выхлопного») сводятся к основе
   («выхлопн»), остальные — к основе без последней буквы окончания.
2. **Объект листа.** В каждом предложении листа ищется цепочка
   «объект + падежное окончание»; окончание должно совпасть с окончанием
   слова в вопросе («выхлопное устройство… состоит» на листе и
   «выхлопное устройство» в вопросе). Цепочка в другом падеже объектом
   ответа не считается: «корпус четвертой и пятой опор» — не «выхлопное
   устройство».
3. **Согласие по виду.** Если после объекта в вопросе назван вид («соединительный
   хомут»), кандидат без этого слова отбрасывается — иначе ответом станет
   другой хомут той же системы.
4. **Глава ATA и режим.** Заголовок листа с кодом другой главы отбрасывает
   кандидата; режим из вопроса («прогрев», «малый газ») обязан стоять в
   предложении или в следующем за ним, если кандидат этот режим не
   отрицает.
5. **Сомнительный OCR.** Заголовок или сама цепочка объекта идут через
   «гребёнку» (:data:`_COMB_RE`: 8+ букв из набора н, е, м, и, ы) —
   кандидат помечается, и ответ несёт пометку «проверьте по скану».

Пустой лист, титул, каталог и карты (:func:`pdfgraph.page_kind.classify_page`)
кандидатами не становятся: это разные флаги, «пустой лист» мусором не
считается.

Побочное следствие (нужное для отчёта): заголовок листа нередко испорчен
OCR («ВЫХЛОННОЕ», «НЕСЕКРЕТНО») — тогда название раздела берётся из
текста листа, а не из заголовка. Поэтому лист, где ответ есть, но
название испорчено, по-прежнему даёт ответ.
"""

import logging
import re
from dataclasses import dataclass, field
from functools import lru_cache

from pdfgraph.page_kind import classify_page
from pdfgraph.query import Fragment
from pdfgraph.store import Store
from pdfgraph.textclean import _COMB_RE, clean_search_text_mapped
from pdfprepare.normalize import normalize_for_search

logger = logging.getLogger(__name__)

#: Сколько предложений листа просматривать в поисках ответа.
MAX_SCAN_SENTENCES = 200
#: Сколько разбирать предложение, начинающееся с номера пункта («2.3.
#: Соединительный хомут … состоит из двух половин…»); дальше обычно идёт
#: следующий пункт листа.
HEADING_SCAN_CHARS = 600
#: Максимальная длина ответа. Перечень и условия обрываются не по длине,
#: а по концу перечня (:func:`_list_end`); предел страхует от разросшейся
#: таблицы.
MAX_MATCH_CHARS = 1500
#: Ошибка OCR в заголовке: столько пар смежных различающихся букв в слове
#: («ВЫХЛОННОЕ» против «ВЫХЛОПНОЕ»). Одна пара — нормальная опечатка скана,
#: две и больше — название раздела не подтверждается.
MAX_TITLE_ERR = 2

#: Вопросительные слова: объект стоит после них, а не глагол «для чего
#: предназначен…».
WH_WORDS = frozenset({"что", "какой", "какая", "какое", "какие", "каков",
                      "чему", "чем", "чём", "чего", "скольких", "сколько",
                      "где", "куда", "откуда", "когда", "почему", "зачем",
                      "каком", "какую", "каким", "какого", "каких"})
#: Глаголы и краткие формы, которые объектом не являются: «состоит»,
#: «должно быть», «предназначен».
VERB_WORDS = frozenset({"состоит", "состоят", "предназначен",
                        "предназначено", "предназначены", "служит", "служат",
                        "входит", "входят", "включает", "включаются",
                        "находится", "находятся", "должно", "должен",
                        "должна", "быть", "можно", "нужно", "надо",
                        "применяется", "применяются", "образует",
                        "происходит", "происходят", "отличается", "является",
                        "распределяется", "зависит", "зависят", "равен",
                        "равна", "равно", "устроен", "устроена"})
#: Вопрос о действиях: объект — то, на что направлено действие.
ACTION_WORDS = frozenset({"включить", "включать", "включается", "ставится",
                          "установить", "устанавливается", "залить",
                          "заливается", "замерить", "измерить", "выполнить",
                          "выполнять", "открыть", "закрыть", "снять",
                          "убрать", "поставить", "поставить", "ставить"})
#: Глаголы процедур: первый вопрос-фрагмент «Как опрессовать/проверить …»
#: объектом вопроса не является (его нет в книге вовсе — это ловушка).
PROCEDURE_VERBS = frozenset({"опрессовать", "опрессовывать", "продуть",
                             "продувать", "заправить", "заправлять",
                             "смазать", "промыть", "испытать", "испытывать",
                             "отрегулировать", "регулировать", "проверить",
                             "проверять"})
#: Слова-признаки вопроса («какое давление…», «чему равен ресурс…»):
#: объектом ответа они не являются, объект — вторая часть вопроса.
FEATURE_WORDS = frozenset({"назначение", "предназначение", "устройство",
                           "конструкция", "состав", "принцип", "работа",
                           "давление", "температура", "момент", "ресурс",
                           "срок", "масса", "вес", "тип", "количество",
                           "уровень", "напряжение", "мощность", "расход",
                           "объём", "объем", "скорость", "число", "частота",
                           "периодичность", "расстояние", "угол", "время",
                           "норма", "значение", "величина", "порядок",
                           "процедура", "методика", "способ",
                           "сопротивление", "наработка", "износ", "люфт",
                           "материал", "марка"})
#: Как узнать, что именно нужно узнать (состав, назначение, число) —
#: это не объект вопроса и в тексте книги не ищется.
ASPECT_WORDS = FEATURE_WORDS | frozenset({"устроен", "устроена", "устроено"})
#: Признак вопроса о пожаре и объект ответа на такой вопрос. В книге
#: сценарий описан через сигнализацию и табло (ПОЖАР ЛЕВ. ДВ., лампа 38/9),
#: а не через слово «табло» в описании: ответ ищется по слову «сигнализация».
FIRE_WORDS = frozenset({"пожар", "пожаре", "возгорании", "загорании"})
FIRE_OBJECT = ("реле",)
#: Место пожара из вопроса: «в отсеке левого двигателя».
FIRE_SCOPE_RE = re.compile(r"в\s+отсеке\s+([^,.;?)]{2,60})", re.I)
#: Признак того, что сценарий на листе — о конкретном отсеке.
FIRE_SCENARIO_RE = re.compile(r"при\s+возникновении\s+пожара", re.I)
#: Действия в сценарии пожара: что происходит при пожаре.
FIRE_ACTION_WORDS = frozenset({"срабатывает", "сработают", "срабатывает,",
                               "загорится", "загорается", "загораются",
                               "гаснет", "поступает", "подается",
                               "образует", "включается", "выполняется"})
#: Признаки вопроса о числе: объект — вторая часть, а не эта группа.
NUMBER_WORDS = frozenset({"давление", "температура", "момент", "ресурс",
                          "масса", "вес", "уровень", "напряжение",
                          "сопротивление", "угол", "расстояние", "скорость",
                          "наработка", "время", "периодичность",
                          "количество", "мощность", "расход", "частота",
                          "тип", "марка", "срок", "износ", "люфт",
                          "материал", "точность"})
#: Признаки вопроса о перечне и устройстве.
COMPOSITION_WORDS = frozenset({"состав", "устройство", "конструкция"})
#: Признаки вопроса о назначении и работе.
PURPOSE_WORDS = frozenset({"назначение", "предназначение", "работа",
                           "принцип"})

#: Вопросительные и служебные слова, с которых объект не начинается.
STOP_WORDS = frozenset({"и", "или", "а", "но", "этот", "эта", "это",
                        "все", "весь", "вся", "при", "для", "на", "в", "во",
                        "с", "со", "к", "по", "из", "от", "о", "об", "у",
                        "же", "ли", "не", "ни", "как", "так", "там", "здесь",
                        "между", "над", "под", "за", "через", "после", "до",
                        "без", "около", "вокруг", "чем", "чему", "чего"})
#: Падежные окончания русских существительных/прилагательных (длинные
#: первыми): короче двух букв окончание не берётся.
CASE_ENDINGS = ("ями", "ами", "ему", "ому", "ыми", "ими", "ого", "его",
                "ая", "яя", "ое", "ее", "ые", "ие", "ый", "ий", "ой",
                "ей", "ую", "юю", "ом", "ем", "ам", "ям", "ах", "ях",
                "ов", "ев", "ью", "ия", "ии", "ию", "ы", "и", "а", "я",
                "о", "е", "у", "ю", "ь")
#: Признак прилагательного: окончание слова.
ADJ_ENDINGS = ("ый", "ий", "ой", "ая", "яя", "ое", "ее", "ые", "ие",
               "ого", "его", "ому", "ему", "ым", "им", "ыми", "ими",
               "ую", "юю", "ых", "их")

#: Токен: буквы/цифры с внутренними дефисами и точками («ТВ3-117», «АИ-9В»).
WORD_RE = re.compile(r"[А-Яа-яЁёA-Za-z0-9]+(?:[-/][А-Яа-яЁёA-Za-z0-9]+)*")
#: Номер пункта в начале предложения: «2.3.», «2.3.16.», «1.».
SECTION_HEAD_RE = re.compile(r"^\s*(\d{1,2}(?:\.\d{1,2}){0,2})\.\s+(?=[А-ЯЁA-Z«\"])")
#: Код раздела ATA в шапке листа: «072.58.00», «026.10.00».
SECTION_CODE_RE = re.compile(r"^\d{2,3}\.\d{2}\.\d{2}$")
#: Число с необязательным знаком: 13,5; 3,5; 0,5; 4,8; 0,25; 150.
VALUE_RE = re.compile(r"(?<![А-Яа-яЁёA-Za-z])[+\-\u2212]?\d+(?:[.,]\d+)?")
#: Режим из вопроса: «на режиме …», «при температуре …».
MODE_RE = re.compile(r"(?:на\s+режиме|при\s+температуре|"
                     r"при\s+скорости|при\s+давлении)\s+([^,.;?]{2,60})", re.I)


@dataclass(frozen=True)
class ObjectTerm:
    """Слово объекта из вопроса: основа и падежное окончание.

    ``adj`` — слово с окончанием прилагательного («выхлопное»): основа
    («выхлопн») ищется с любым окончанием той же группы; иначе окончание
    должно совпасть буква в букву («патрубка» на листе и в вопросе).
    """

    word: str
    stem: str
    ending: str
    adj: bool


@dataclass(frozen=True)
class QuestionObject:
    """Объект вопроса и его признаки (изделие, агрегат, глава, режим)."""

    #: Слова объекта в порядке вопроса: «соединительный хомут».
    terms: tuple[ObjectTerm, ...]
    #: Слово-вид объекта: последнее слово объекта («хомут»).
    head: str
    #: Слова-признаки вопроса: «назначение», «устройство» — их в книге не
    #: ищут, они описывают, что именно нужно узнать.
    features: tuple[str, ...] = ()
    #: Тип вопроса: «number» (число), «composition» (перечень),
    #: «description» (устройство/назначение/работа), «procedure».
    kind: str = "description"
    #: Режим из вопроса: («при прогреве», «малого газа») — словосочетания,
    #: обязательные рядом с ответом.
    modes: tuple[str, ...] = ()
    #: Глава ATA из вопроса («078.00»), если указана.
    ata: str = ""
    #: Фраза «в отсеке …» из вопроса о пожаре: сценарий должен быть о ней.
    fire_scope: str = ""

    def __bool__(self) -> bool:
        """Объект найден, а не пустой."""
        return bool(self.terms)

    @property
    def fires(self) -> bool:
        """Вопрос о пожаре в отсеке."""
        return bool(self.fire_scope)


@dataclass
class Match:
    """Дословный фрагмент о том же объекте с его номером пункта."""

    document: str
    page: int
    #: Номер пункта, под которым стоит фрагмент: «2.3.», «1.2.».
    clause: str
    #: Дословный срез исходного текста листа (со знаком разрыва строки).
    text: str
    #: Ошибка OCR в цепочке объекта или в соседнем заголовке листа.
    uncertain: bool = False
    #: Вопрос о назначении — текст должен сказать «для чего» («предназначен»).
    purpose: bool = False
    #: Вопрос о перечне — текст должен содержать перечень.
    list_expected: bool = False




# --- нормализация и основы ---------------------------------------------------


def _norm(text: str) -> str:
    """Сравнительная форма текста: нижний регистр, ё→е (без чистки OCR).

    Чистка заполнителей режет «гребёнку» посреди слова и сдвигает
    сравнение; для сравнения объекта она не нужна, а для среза — вредна.
    """
    return normalize_for_search(text or "")


def has_ocr_noise(token: str) -> bool:
    """В слове есть «гребёнка» OCR: 8+ букв из набора н, е, м, и, ы."""
    return bool(_COMB_RE.search(token or ""))


def _tokens(text: str) -> list[str]:
    """Слова текста в нижнем регистре, точки и запятые не входят в слово."""
    return [match.group(0).lower() for match in WORD_RE.finditer(text or "")]


def _fire_ok(obj: QuestionObject, window: str, page_head: str = "") -> bool:
    """Сценарий листа — о пожаре в том же отсеке, что в вопросе.

    Строки подготовки к работе и сценарии других отсеков («обогревателя
    КО-50», «АИ-9В») в ответ не идут: они о другом объёме. Название отсека
    из вопроса может стоять выше («… в отсеке левого двигателя)»), а сам
    сценарий идти ниже («Реле (35/9) срабатывает … Загорится табло»),
    поэтому проверяется кусок вместе с началом листа.
    """
    scope_words = [word for word in _tokens(obj.fire_scope)
                   if word not in STOP_WORDS and not word.isdigit()]
    tokens = {word[:6] for word in _tokens(window + "\n" + page_head)}
    if scope_words and not all(word[:6] in tokens for word in scope_words):
        return False
    return bool(re.search(r"пожар", window, re.I)) and any(
        verb in _tokens(window) for verb in FIRE_ACTION_WORDS)


def stem_of(word: str) -> tuple[str, str]:
    """Основа слова и его падежное окончание.

    Окончание — самое длинное из :data:`CASE_ENDINGS`, оставляющее основу не
    короче четырёх букв: «сигнализация» — основа целиком (иначе «сигнализац»
    против «сигнализаци»), «хомут» — основа «хомут», «патрубка» — «патрубк».
    """
    low = (word or "").lower()
    for ending in CASE_ENDINGS:
        if low.endswith(ending) and len(low) - len(ending) >= 4:
            return low[: -len(ending)], ending
    return low, ""


def _is_adj(word: str) -> bool:
    """Слово с окончанием прилагательного."""
    return (word or "").lower().endswith(ADJ_ENDINGS)


def _adj_stem(word: str) -> str:
    """Основа прилагательного: «выхлопное» → «выхлопн»."""
    low = (word or "").lower()
    for ending in ADJ_ENDINGS:
        if low.endswith(ending) and len(low) - len(ending) >= 3:
            return low[: -len(ending)]
    return low


def make_term(word: str) -> ObjectTerm:
    """Построить терм объекта из слова вопроса."""
    low = (word or "").lower()
    if _is_adj(low):
        return ObjectTerm(word=low, stem=_adj_stem(low), ending="", adj=True)
    base, ending = stem_of(low)
    return ObjectTerm(word=low, stem=base, ending=ending, adj=False)


def term_matches(term: ObjectTerm, word: str) -> bool:
    """Слово листа подтверждает терм объекта (падежное окончание).

    Прилагательное вопроса совпадает с любой формой той же основы
    («выхлопное» — «выхлопного»); обычное слово — с той же основой и тем
    же окончанием, что в вопросе, либо с основой целиком («сигнализация» —
    «сигнализация» и «сигнализации»: окончание не отделяется, если основа
    короче четырёх букв или слово длиннее «типового»).
    """
    low = (word or "").lower()
    if not low:
        return False
    if term.adj:
        if _is_adj(low) and _adj_stem(low) == term.stem:
            return True
        base, _ending = stem_of(low)
        return base.startswith(term.stem[: max(4, len(term.stem) - 1)])
    if low == term.word:
        return True
    base, ending = stem_of(low)
    if base == term.stem and ending == term.ending:
        return True
    # Основа короткая или слово в другой форме с тем же началом
    # («сигнализация» — «сигнализации», «табло» — «табло»).
    return len(term.stem) <= 5 and low.startswith(term.stem)


def stem_match(left: str, right: str) -> bool:
    """Две основы — одна и та же форма слова.

    Сравнение по началу: основа короткой формой считается общим началом
    длиной не меньше четырёх букв («сигнализаци» и «сигнализация»).
    """
    if not left or not right:
        return False
    if left == right:
        return True
    short = min(len(left), len(right))
    return short >= 4 and left[:short] == right[:short]


def designations(question: str) -> list[str]:
    """Обозначения из вопроса («АИ-9В», «ТВ3-117») — обязательны в тексте.

    Счётный вопрос не берётся: «двух винтов», «трёх групп» — это число, а
    не обозначение изделия.
    """
    return [token for token in _tokens(question)
            if any(ch.isdigit() for ch in token)
            and any(ch.isalpha() for ch in token)]

# --- срезы листа -------------------------------------------------------------


def _spans_for(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Очищенная копия текста и карта позиций для сравнения объектов.

    Окончание ``\\r`` (сканы сохраняют разрывы строк) срезается, чтобы
    позиция символа не указывала на перевод строки.
    """
    cleaned, spans = clean_search_text_mapped(text)
    fixed: list[tuple[int, int]] = []
    for start, end in spans:
        while end > start + 1 and text[end - 1] in "\r\n":
            end -= 1
        while start < end - 1 and text[start] in "\r\n":
            start += 1
        fixed.append((start, end))
    return cleaned, fixed


def _quote(plain: str, start: int, end: int, text: str) -> str:
    """Дословный срез листа для найденного куска.

    Куски листа (строки, абзац) не пересекают «гребёнку»: она стоит на
    отдельной строке заполнителя. Поэтому кусок берётся из исходника
    целиком — по номеру строки, без чистки, — а «гребёнка», попавшая в
    начало или конец куска, отрезается по словам объекта.
    """
    src = text.replace("\r\n", "\n").replace("\r", "\n").replace("\v", "\n")
    # Та же разрезка на строки, что в _plain: номер пункта внутри строки
    # начинает новую строку. Иначе номера строк в двух текстах не сходятся.
    src = re.sub(r"\s+(?=\d{1,2}(?:\.\d{1,2}){1,2}\.\s+[А-ЯЁ])", "\n ", src)
    src_lines = src.split("\n")
    plain_lines = plain.split("\n")
    if len(src_lines) != len(plain_lines):
        logger.debug("К53: чистка изменила число строк, срез невозможен")
        return ""
    first = _line_index(plain_lines, start)
    last = _line_index(plain_lines, max(start, end - 1))
    if first < 0 or last < 0 or last < first:
        return ""
    chunk = "\n".join(src_lines[first:last + 1])
    chunk = _trim_noise(chunk)
    if not chunk:
        return ""
    return chunk


def _line_index(lines: list[str], position: int) -> int:
    """Номер строки, в которую попадает позиция."""
    offset = 0
    for index, line in enumerate(lines):
        if offset <= position <= offset + len(line):
            return index
        offset += len(line) + 1
    return -1


def _trim_noise(chunk: str) -> str:
    """Убрать «гребёнку» с краёв куска, не трогая середину.

    «гребёнка» — 8+ букв из набора н, е, м, и, ы посреди строки (заполнитель
    таблицы). Внутри куска она остаётся дословно; на краю — обрезается
    вместе с примыкающими точками, иначе ответ начинался бы с «нмненнн».
    """
    lines = chunk.split("\n")
    while lines and _edge_noise(lines[0]):
        lines[0] = _COMB_RE.sub("", lines[0]).strip(" .;:,")
        if lines[0]:
            break
        lines.pop(0)
    while lines and _edge_noise(lines[-1]):
        lines[-1] = _COMB_RE.sub("", lines[-1]).strip(" .;:,")
        if lines[-1]:
            break
        lines.pop()
    return "\n".join(lines).strip()


def _edge_noise(line: str) -> bool:
    """Строка заполнителя: «гребёнка» и точки, без обычных слов."""
    stripped = _COMB_RE.sub(" ", line)
    stripped = re.sub(r"[.\s]*", "", stripped)
    return not stripped and bool(_COMB_RE.search(line))
    return ""


def _word_count(text: str) -> int:
    """Число слов в тексте."""
    return len(text.split())


def _word_offset(line: str, count: int) -> int | None:
    """Позиция начала ``count``-го слова строки (0 — начало строки)."""
    if count <= 0:
        return 0
    found = 0
    in_word = False
    for index, char in enumerate(line):
        if char.isspace():
            in_word = False
            continue
        if not in_word:
            found += 1
            in_word = True
            if found == count:
                return index
    return None


def _plain(text: str) -> str:
    """Текст листа без OCR-«гребёнки» и с нормальными переводами строк.

    Только для сравнения объектов: в слове «насынноннененннненнненн» вместо
    заполнителя стоит слово объекта. Дословная цитата строится по
    исходнику (:func:`_quote`), поэтому «гребёнка» вырезается, а не
    заменяется; ``\\r`` и одиночные строки таблиц (``\\v``) становятся
    переводами строк — иначе вся таблица была бы одной строкой и объект
    «масла» из заголовка склеивался бы со значением другого пункта.
    """
    cleaned, _spans = clean_search_text_mapped(text.replace("\r\n", "\n")
                                               .replace("\r", "\n")
                                               .replace("\v", "\n"))
    # Строка таблицы норм склеивает два пункта («… 0,3 л/ч 2.3.16. Давление
    # масла…»): новый номер пункта начинает новую строку, иначе заголовок
    # одного пункта тянул бы за собой значение другого. Перед номером
    # ставится обычный пробел, чтобы длина строки не менялась: карта
    # позиций исходника остаётся верной.
    return re.sub(r"\s+(?=\d{1,2}(?:\.\d{1,2}){1,2}\.\s+[А-ЯЁ])", "\n ",
                  cleaned)


def _slices(text: str, spans: list[tuple[int, int]],
            start: int, end: int) -> str:
    """Дословный срез исходника по диапазону очищенного текста."""
    if not spans or start >= end:
        return ""
    start = max(0, start)
    end = min(end, len(spans))
    return text[spans[start][0]:spans[end - 1][1]]


#: Конец предложения: точка, вопрос или восклицание с концом строки.
_SENTENCE_END_RE = re.compile(r"[.;!?](?=\s|$)|\n")
#: Заголовок раздела листа: «ВЫХЛОПНОЕ УСТРОЙСТВО - ОПИСАНИЕ И РАБОТА».
_TITLE_SPLIT_RE = re.compile(r"\s(?:-|—|–)\s|:")
#: Заголовок раздела заканчивается словом-признаком листа.
TITLE_TAIL_WORDS = frozenset({"работа", "работа.", "описание", "устройство",
                              "назначение", "сведения", "данные",
                              "неисправности", "технологическая", "карта",
                              "контроль", "проверка", "обслуживание"})


def page_title(text: str) -> str:
    """Название раздела листа (для проверки «о том же объекте»).

    Заголовок листа в сканах идёт вперемешку с пометками и штампом
    («TB3-117 РУКОВОДСТВО МО ТЕХНИЧЕСКОЙ ЭНСПЛУАТАЦИИ ВЫХЛОННОЕ
    УСТРОЙСТВО - ОПИСАНИЕ И РАБОТА»). Название — слова правой части строки,
    под которой стоит код раздела («072.58.00», «026.10.00»): до служебного
    слова или до четырёх слов, включая признак («ОПИСАНИЕ», «РАБОТА»).
    """
    lines = [line for line in (text or "").splitlines() if line.strip()]
    target = -1
    for index, line in enumerate(lines):
        first = _tokens(line)
        if first and SECTION_CODE_RE.match(first[0]):
            target = index
            break
    source = lines[target - 1] if target > 0 else (lines[0] if lines else "")
    words = _tokens(source)
    tail: list[str] = []
    for word in reversed(words):
        if word in STOP_WORDS:
            break
        tail.append(word)
        if len(tail) >= 4 or word_is_tail([word]):
            break
    return " ".join(reversed(tail))


def word_is_tail(words: list[str]) -> bool:
    """Среди слов есть признак заголовка раздела («работа», «описание»)."""
    return any(word in TITLE_TAIL_WORDS for word in words)


def _sentences(text: str) -> list[tuple[int, int, str]]:
    """Предложения листа: (начало, конец, номер пункта) в позициях оригинала."""
    out: list[tuple[int, int, str]] = []
    start = 0
    for match in _SENTENCE_END_RE.finditer(text):
        end = match.end()
        piece = text[start:end]
        if piece.strip():
            clause = ""
            head = SECTION_HEAD_RE.match(piece)
            if head:
                clause = head.group(1) + "."
            out.append((start, end, clause))
        start = end
        if len(out) >= MAX_SCAN_SENTENCES:
            break
    if start < len(text) and text[start:].strip():
        out.append((start, len(text), ""))
    return out


def _list_end(body: str, start: int) -> int:
    """Конец перечня: последний пункт, начатый с «—» или «-» и не оборванный.

    Ответ о составе не обрезается посередине перечня: если последняя строка
    начинается со знака тире, но не заканчивается разделителем, она
    отбрасывается — неполный пункт цитатой не выдаётся.
    """
    lines = body[start:].split("\n")
    last_item = -1
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(("—", "–", "-", "•")):
            last_item = index
    if last_item <= 0:
        return len(body)
    for index in range(last_item, 0, -1):
        stripped = lines[index].strip()
        if not stripped.startswith(("—", "–", "-", "•")):
            continue
        if stripped.endswith((".", ";", ":")):
            return start + len("\n".join(lines[:index + 1]))


# --- дословные помощники -----------------------------------------------------


def _word_positions(text: str) -> list[tuple[int, int]]:
    """Позиции слов в исходном тексте (для среза по слову)."""
    return [(match.start(), match.end()) for match in WORD_RE.finditer(text)]


def _next_window(text: str, spans: list[tuple[int, int]], end: int) -> str:
    """Следующее предложение листа (для условия-режима после ответа)."""
    rest = text[end:]
    match = _SENTENCE_END_RE.search(rest)
    piece = rest[: match.end()] if match else rest
    return _norm(piece)


def _designations_ok(needed: list[str], window: str,
                     page_lead: str = "") -> bool:
    """Обозначения вопроса стоят в ответе.

    Обозначение, вынесенное в шапку листа («ВСУ SAFIR» наверху), стоит в
    заголовке, а не в самом ответе: принимается совпадение в тексте ответа
    или в первых строках листа (``page_lead``).
    """
    if not needed:
        return True
    tokens = _tokens(window)
    if window:
        tokens += _tokens(page_lead)
    # Слово-вид объекта тоже годится: «устройство» в вопросе, «вЫХЛОННОЕ
    # УСТРОЙСТВО» в шапке листа (сбой OCR первой буквы).
    return all(token in tokens for token in needed)


def _title_ok(obj: QuestionObject, title: str) -> bool:
    """Название листа не о чужом объекте той же системы.

    Если в заголовке листа есть название объекта в другом падеже и нет
    совпадения в падеже вопроса, ответ этого листа — о другом объекте
    (ломкий пример: «соединительный хомут» в вопросе и заголовок «… ХОМУТА»
    на листе о замене кабеля). Сбой OCR в заголовке («ВЫХЛОННОЕ») —
    исключение: испорченное слово названием другого объекта не считается.
    """
    if not title:
        return True
    head = obj.terms[-1]
    other_case = False
    same_base = False
    for word in _tokens(title):
        if designations(word) or has_ocr_noise(word):
            continue
        base, ending = stem_of(word)
        if not stem_match(base, head.stem):
            continue
        # Формой объекта считается та же основа; окончание сравнивается
        # только когда оно есть у слова вопроса («хомут» — «хомута»).
        if not head.ending or ending == head.ending:
            same_base = True
        else:
            other_case = True
    return same_base or not other_case


def _modes_ok(obj: QuestionObject, window: str, following: str) -> bool:
    """Режим вопроса стоит в предложении или в следующем за ним."""
    for mode in obj.modes:
        words = [word for word in _tokens(mode) if word not in STOP_WORDS]
        if not words:
            continue
        if all(word in _tokens(window) for word in words):
            continue
        if all(word in _tokens(following) for word in words):
            continue
        return False
    return True


def _answer_end(body: str, end: int, chain_end: int, lowered: list[str]) -> int:
    """Конец ответа в предложении: конец перечня или граница следующего пункта.

    Ответ — от начала предложения до конца перечня (пункты с «—»); если
    перечня нет, до конца предложения. Предложение, которое начинается с
    заголовка пункта («2.4. …»), обрывается на начале следующего заголовка.
    """
    tail = body[chain_end:]
    dash_list = re.search(r"(?:^|\s)[—–-]\s", tail)
    if dash_list:
        return _list_end(body, 0)
    head = SECTION_HEAD_RE.match(body)
    if head:
        following = re.search(r"\d{1,2}(?:\.\d{1,2}){1,2}\.\s+[А-ЯЁ]", body)
        if following:
            return following.start()
        return min(end, HEADING_SCAN_CHARS)
    return end


# --- поиск объекта на листе --------------------------------------------------

#: Сколько дополнительных прилагательных после терма допустимо в цепочке.
CONTINUATION_WORDS = 1


def _chain_ends(words: list[str], start: int, terms: tuple[ObjectTerm, ...]
                ) -> tuple[int, bool] | None:
    """Конец цепочки объекта на листе, начиная с ``start``.

    Термы идут подряд; после терма допустимо не больше
    :data:`CONTINUATION_WORDS` прилагательных («соединительный хомут» →
    «соединительного хомута»). Возвращает индекс слова, на котором цепочка
    закончилась, и признак «в цепочке был сбой OCR».
    """
    index = start
    noisy = False
    for term in terms:
        if index >= len(words) or not term_matches(term, words[index]):
            # прилагательные перед термом («внутренний корпус») в объект
            # вопроса не входят: цепочка начинается с первого терма.
            return None
        noisy = noisy or has_ocr_noise(words[index])
        index += 1
        extra = 0
        while (index < len(words) and _is_adj(words[index])
               and extra < CONTINUATION_WORDS):
            index += 1
            extra += 1
    return index, noisy

    return index, noisy


def find_matches(store: Store, question: str, fragments: list[Fragment],
                 obj: QuestionObject | None = None,
                 use_titles: bool = False) -> list[Match]:
    """Дословные фрагменты о том же объекте на листах выдачи.

    Порядок — как в выдаче: лист, который поиск поставил выше, идёт первым.
    Листы с пометкой «мусор» и без текста пропускаются; титул, каталог и
    карты кандидатами не считаются (:func:`page_kind`). При ``use_titles``
    в пул добавляются названия разделов листов (заголовок в сканах нередко
    испорчен OCR, и заголовочные слова объекта там нет, а название
    сохранилось на карте каталога — «соединительный хомут»).
    """
    obj = obj if obj is not None else question_object(question)
    if not obj:
        return []
    matches: list[Match] = []
    seen: set[tuple[str, int]] = set()
    for fragment in fragments:
        key = (fragment.document, fragment.page)
        if key in seen:
            continue
        seen.add(key)
        text = store.page_text(fragment.document, fragment.page) or ""
        if not text.strip():
            continue
        for match in page_matches(obj, question, fragment.document,
                                  fragment.page, text):
            matches.append(match)
    if matches or not use_titles:
        return matches
    for document, page, text in _title_pages(store, obj.terms[-1]):
        matches.extend(page_matches(obj, question, document, page, text))
    return matches


def _title_pages(store: Store, head: ObjectTerm) -> list[tuple[str, int, str]]:
    """Листы, в названии раздела которых есть слово-вид объекта."""
    rows = store.titles_like(head.stem) if hasattr(store, "titles_like") else []
    pages: list[tuple[str, int, str]] = []
    for document, page in rows[:10]:
        text = store.page_text(document, page) or ""
        if text.strip():
            pages.append((document, page, text))
    return pages


def _has_object(text: str, terms: tuple[ObjectTerm, ...]) -> bool:
    """В тексте назван объект вопроса — весь или его вид.

    Объект целиком («выхлопное устройство») или его вид («Соединительный
    хомут», «узлов») — оба варианта ответ про тот же объект; сбой OCR в
    адъективе («вЫХЛОННОЕ») вид не отменяет: начало слова объекта не
    короче четырёх букв.
    """
    words = [word.lower() for word in WORD_RE.findall(text)]
    head = terms[-1]
    return any(term_matches(head, word) for word in words) \
        or _head_prefix(words, head)


def _head_prefix(words: list[str], head: ObjectTerm) -> bool:
    """Слово начинается на основу объекта (сбой OCR в окончании).

    «устройствс», «сигнализации» — начало совпадает с основой вопроса.
    """
    stem = head.stem
    if len(stem) < 4:
        return False
    return any(word.startswith(stem) for word in words)


def _line_of(text: str, position: int) -> str:
    """Строка листа, в которую попадает позиция."""
    return text[_line_start(text, position):_line_end(text, position)]


def page_matches(obj: QuestionObject, question: str, document: str,
                 page: int, text: str) -> list[Match]:
    """Кандидаты ответа на одном листе.

    Пустой/битый лист, титул, каталог и служебная страница кандидатами не
    становятся — это разные флаги: «пустой лист» мусором не считается.
    Отбраковка не молчит: причина уходит в лог с номером листа.

    Ответ ищется по строкам листа. Строка-заголовок пункта («2.3.16.
    Давление масла на режиме …») и его текст ниже — одна часть: заголовок
    даёт контекст, а ответ идёт со строк значения («… при прогреве
    двигателя … не более 4,8 кгс/см?»). Строка без имени объекта —
    продолжение части («Половины соединительного хомута стягиваются…»):
    ответ идёт от строки объекта или от строки заголовка пункта.
    """
    kind = classify_page(text)
    if kind in ("title", "catalog", "blank", "service"):
        logger.debug("К53: лист %s:%s — %s, кандидатом не считается",
                     document, page, kind)
        return []
    plain = _plain(text)
    title = page_title(text)
    needed = designations(question)
    out: list[Match] = []
    lines = _lines(plain)
    anchor = -1
    for index, (line_start, line_end) in enumerate(lines):
        if len(out) >= 3:
            break
        line = plain[line_start:line_end]
        if SECTION_HEAD_RE.match(line):
            # Строка-заголовок пункта («2.3.16. Давление масла на режиме …»)
            # даёт контекст для строк значения ниже.
            anchor = index
            continue
        if _has_object(line, obj.terms):
            anchor = index
        if anchor < 0:
            continue
        quote_start, quote_end = lines[anchor][0], line_end
        tail = _block_end(lines, index, plain)
        if tail > line_end:
            # Продолжение части: «Соединительный хомут … Половины
            # соединительного хомута стягиваются двумя винтами (13).»
            quote_end = tail
        window = plain[quote_start:quote_end]
        hit = _chain_in(window, obj.terms, need_adj_prefix=_needs_prefix(obj))
        if obj.fires:
            # Вопрос о пожаре: ответ — сценарий при пожаре именно в отсеке
            # вопроса («… в отсеке левого двигателя)»), а не общие строки
            # подготовки или чужого отсека.
            if not _fire_ok(obj, window, plain[:2000]):
                logger.debug("K53: лист %s:%s — сценарий не о том отсеке",
                             document, page)
                continue
        if not _designations_ok(needed, window, plain[:300]):
            logger.debug("К53: лист %s:%s — обозначение вопроса не в ответе",
                         document, page)
            continue
        if not _title_ok(obj, title):
            logger.debug("K53: лист %s:%s — заголовок о другом объекте %r",
                         document, page, title)
            continue
        if obj.modes and not _modes_ok(obj, window,
                                       plain[line_end:line_end + 600]):
            logger.debug("K53: лист %s:%s — режим вопроса не подтверждён",
                         document, page)
            continue
        quote = _quote(plain, quote_start, quote_end, text).strip()
        if not quote:
            logger.debug("K53: лист %s:%s — дословный срез не получен",
                         document, page)
            continue
        uncertain = bool(hit and hit[2]) or any(
            has_ocr_noise(word) for word in WORD_RE.findall(window[:200]))
        clause = ""
        same_line = re.search(r"\d{1,2}(?:\.\d{1,2}){1,2}\.", line)
        if same_line:
            clause = same_line.group(0)
        out.append(Match(document=document, page=page, clause=clause,
                         text=quote, uncertain=uncertain,
                         purpose=obj.kind in ("purpose", "description"),
                         list_expected=obj.kind == "composition"))
        logger.debug("K53: лист %s:%s п. %s — ответ найден (%d символов)",
                     document, page, clause or "-", len(quote))
        anchor = -1
    return out


def _clause_span(clauses: list[tuple[int, int]], line_start: int,
                 line_end: int) -> tuple[int, int]:
    """Границы абзаца листа, в котором стоит строка.

    Абзац — цепочка соседних предложений (с новой строки — тоже), между
    которыми нет пустой строки: описание объекта часто занимает две-три
    строки с разрывами («Соединительный хомут … состоит … и предназначен
    для крепления верто-\\nлетного насадка …»).
    """
    start = line_start
    end = line_end
    for index, (clause_start, clause_end) in enumerate(clauses):
        if clause_start <= line_start < clause_end:
            start = clause_start
            end = clause_end
            for gap_start, gap_end in clauses[index + 1:]:
                if gap_end - gap_start > MAX_MATCH_CHARS:
                    break
                end = gap_end
            break
    return start, end


def _lines(text: str) -> list[tuple[int, int]]:
    """Строки листа: (начало, конец без перевода строки)."""
    out: list[tuple[int, int]] = []
    start = 0
    for index, char in enumerate(text):
        if char == "\n":
            if index > start and text[start:index].strip():
                out.append((start, index))
            start = index + 1
    if len(text) > start and text[start:].strip():
        out.append((start, len(text)))
    return out


def _block_end(lines: list[tuple[int, int]], index: int, text: str) -> int:
    """Конец части листа, в которой стоит строка объекта.

    Часть — строка объекта и текст ниже до следующего нумерованного пункта
    («2.4.», в том числе посреди строки «… 4,8 кгс/см? 2.3.17.»); строка
    из прописных посреди части (табличный заголовок «Неисправность …»,
    клеймо) и клейма часть не режут. Предел длины — :data:`MAX_MATCH_CHARS`.

    Строка-заголовок части («2.3. Соединительный хомут … состоит …»)
    берётся целиком даже при длинном тексте: это название объекта, и
    оборванное название ответом не будет.
    """
    start = lines[index][0]
    end = lines[index][1]
    for line_start, line_end in lines[index + 1:]:
        if line_start - start > MAX_MATCH_CHARS:
            break
        line = text[line_start:line_end]
        if SECTION_HEAD_RE.match(line) or _numbered_inside(line):
            break
        end = line_end
    return end


def _clause_end(text: str, position: int) -> int:
    """Конец номера пункта, в котором стоит позиция (для среза части).

    Срез — от начала строки до конца строки с номером пункта: описание
    хомута идёт в той же строке («… состоит из двух половин и предназначен»).
    """
    return _line_end(text, position)


def _numbered_inside(line: str) -> bool:
    """Строка-оглавление таблицы норм: номер пункта после заполнителя.

    В таблицах норм строка сначала идёт без номера («Давление масла на
    режиме малого газа ........нмненнннны…»), а номер пункта стоит на
    строке значения («Расход масла ........cscesce teeters escent He более
    0,3 л/ч 2.3.16. Давление масла…»). Новый пункт начинается только со
    строки, где номер стоит первым словом: «2.3.16. Давление масла на
    режиме малого газа …».
    """
    stripped = line.strip()
    if SECTION_HEAD_RE.match(stripped):
        return False
    return bool(re.match(r"^\.{2,}\s*\d{1,2}\.\d{1,2}\.\s", stripped))


def _is_block_head(line: str) -> bool:
    """Строка начинает новую часть листа (номер пункта)."""
    return bool(SECTION_HEAD_RE.match(line.strip()))


def _chain_in(text: str, terms: tuple[ObjectTerm, ...],
              need_adj_prefix: bool = False) -> tuple[int, int, bool] | None:
    """Первая цепочка объекта в тексте (индекс слова, конец, сбой OCR).

    При ``need_adj_prefix`` цепочка считается названием объекта, только если
    перед ней стоит прилагательное вопроса с той же основой: «выхлопное
    устройство», а не «составе выхлопного устройства».
    """
    words = [word.lower() for word in WORD_RE.findall(text)]
    for index in range(len(words)):
        chain = _chain_ends(words, index, terms)
        if chain is None:
            continue
        if need_adj_prefix and (index == 0 or not term_matches(
                terms[0], words[index - 1])):
            continue
        return index, chain[0], chain[1]
    return None


def _head_prefix(words: list[str], head: ObjectTerm) -> bool:
    """Слово-вид объекта начинается на ту же основу (сбой OCR в конце).

    «вЫХЛОННОЕ УСТРОЙСТВО … узлов» на листе, «устройство» в вопросе:
    объект с другой частью предложения (узлов) — тоже ответ о том же
    объекте; основа сбойного слова совпадает в начале.
    """
    return any(word.startswith(head.stem) and len(head.stem) >= 4
               and len(word) > len(head.stem) + 1 for word in words)


def _needs_prefix(obj: QuestionObject) -> bool:
    """Объект вопроса начинается с прилагательного («выхлопное устройство»)."""
    return bool(obj.terms) and obj.terms[0].adj


def _line_start(text: str, position: int) -> int:
    """Начало строки, в которой стоит позиция."""
    return text.rfind("\n", 0, position) + 1


def _line_end(text: str, position: int) -> int:
    """Конец строки (позиция перевода строки), в которой стоит позиция."""
    found = text.find("\n", position)
    return len(text) if found < 0 else found


def _heading_end(text: str, start: int, end: int) -> int:
    """Конец части листа: от строки-заголовка до следующего заголовка.

    Следующий заголовок — строка, начинающаяся с номера пункта («2.4.»).
    Текст части идёт после заголовка и кончается перед ним; предел длины —
    :data:`MAX_MATCH_CHARS`.
    """
    following = re.compile(r"\n\s*(?=\d{1,2}\.\d{1,2})")
    match = following.search(text, end)
    if match and match.start() > end:
        return min(len(text), match.start())
    return min(len(text), start + MAX_MATCH_CHARS)


# --- проверка ответа и отказ -------------------------------------------------

#: Слово, которым книга объявляет перечень («состоит из следующих»).
LIST_WORDS = frozenset({"состоит", "состоят", "включает", "входят", "входит",
                        "включают"})
#: Глаголы назначения: ими книга отвечает «для чего предназначен …».
PURPOSE_VERBS = frozenset({"предназначен", "предназначено", "предназначены",
                           "служит", "служат", "обеспечивает",
                           "обеспечивают", "применяется", "применяются"})
#: Условия: в ответе они идут дословно вместе с ответом.
CONDITION_RE = re.compile(r"\b(при|на|в)\b[^.]{0,80}?"
                          r"\b(температур|режим|скорост|давлени)\w*", re.I)


def _has_list(text: str) -> bool:
    """В тексте перечень: пункты с «—» или с «;».

    Перечень, записанный через точку с запятой в одной строке («…узлов:
    корпуса …; выхлопного патрубка; соединительного хомута.»), кончается
    точкой — это норма, а не оборванный список.
    """
    body = text or ""
    dashes = len(re.findall(r"(?:^|\s)[—–-]\s", body))
    semicolons = body.count(";")
    return dashes >= 1 or semicolons >= 1


def _has_purpose(text: str) -> bool:
    """В тексте сказано, для чего объект нужен."""
    return any(word in PURPOSE_VERBS for word in _tokens(text))


def _has_values(text: str) -> bool:
    """В тексте есть числа (в том числе «не более 4,8»)."""
    return bool(VALUE_RE.search(text or ""))


def match_verdict(obj: QuestionObject, match: Match) -> str:
    """Годится ли найденный фрагмент ответом на вопрос этого типа.

    Возвращает ``""`` — годится, иначе причину, почему нет:
    ``number`` — в вопросе о числе, а фрагмент числа не содержит;
    ``purpose`` — в вопросе о назначении, а фрагмент не говорит «для чего»;
    ``composition`` — в вопросе о перечне, а фрагмент перечня не содержит.
    """
    if obj.kind == "number" and not _has_values(match.text):
        return "number"
    if match.purpose and not _has_purpose(match.text):
        return "purpose"
    if match.list_expected and not _has_list(match.text):
        return "composition"
    return ""


def _sentence_ends(body: str) -> list[int]:
    """Позиции границ строк в очищенном предложении."""
    return [match.end() for match in re.finditer(r"\n", body)]


def select_answer(store: Store, question: str, fragments: list[Fragment],
                  obj: QuestionObject | None = None) -> tuple[Match | None,
                                                              list[Match]]:
    """Лучший фрагмент-ответ и все найденные (для отчёта).

    Из найденных берётся первый по порядку выдачи, который подходит по типу
    вопроса. Если ни один не подходит, ответа нет: отказ, а не «ближайший»
    фрагмент.
    """
    found = find_matches(store, question, fragments, obj)
    for match in found:
        if not match_verdict(obj if obj is not None else question_object(
                question), match):
            return match, found
    return None, found



def question_object(question: str) -> QuestionObject:
    """Разобранный объект вопроса (кэш по нормализованному тексту)."""
    return _cached_object(_norm(question))


@lru_cache(maxsize=2048)
def _cached_object(low: str) -> QuestionObject:
    """Разобранный объект вопроса по нормализованному тексту (кэш)."""
    return _parse_object(low)


def _parse_object(low: str) -> QuestionObject:
    """Объект вопроса: группа существительного и его признаки.

    Вопрос режется на части по запятой и «или»; объект ищется в самой
    содержательной части — с прилагательным перед существительным
    («выхлопное устройство», «соединительный хомут»), — а не в части о
    числе или о назначении, где стоит только слово-признак («давление
    масла», «назначение ЭРД»). Слова-признаки и служебные слова объектом
    не считаются: объект — то, о чём спрашивают, а признак — что именно
    нужно узнать. Вид объекта — последнее слово объекта.
    """
    low = _norm(low)
    modes = tuple(" ".join(match.group(1).split())
                  for match in MODE_RE.finditer(low))
    mode_words = {word for mode in modes for word in _tokens(mode)}
    #: Скобки режут вопрос: «ЭРД (контур ТК)» и «назначение» — разные части.
    clauses = [clause for clause in re.split(r"[,;:()]|\sили\s", low)
               if clause.strip()]
    best_words: list[str] = []
    best_score = (-1, -1, -1, -1, -1)
    features: list[str] = []
    for clause in clauses:
        words = _object_words(clause, mode_words)
        if not words:
            continue
        adj_before_noun = sum(1 for index in range(len(words) - 1)
                              if _is_adj(words[index]))
        has_designation = sum(1 for word in words
                              if any(ch.isdigit() for ch in word))
        # Объект — то, о чём вопрос: часть с прилагательным, с обозначением
        # («АИ-9В»), с существительным на конце и без слова-признака («какой
        # крутящий момент затяжки …» — часть с «затяжки», а не с «момент»).
        words_noun = bool(words) and not _is_adj(words[-1]) \
            and words[-1] not in ASPECT_WORDS
        words_clean = not any(word in ASPECT_WORDS for word in words)
        noun_end = bool(words) and not _is_adj(words[-1])
        score = (has_designation > 0, words_clean, noun_end,
                 has_designation + adj_before_noun, len(words))
        if score > best_score:
            best_score, best_words = score, words
        features.extend(word for word in _tokens(clause)
                        if word in FEATURE_WORDS)
    if not best_words:
        return QuestionObject(terms=(), head="",
                              features=tuple(dict.fromkeys(features)),
                              modes=modes)
    if any(word in FIRE_WORDS for word in _tokens(low)):
        # Ответ на вопрос о пожаре — не слово «табло», а сами табло: в книге
        # они обозначены надписями (ПОЖАР ЛЕВ. ДВ.) и лампой (38/9), поэтому
        # объектом становится пожарная сигнализация главы.
        best_words = list(FIRE_OBJECT)
        scope_match = FIRE_SCOPE_RE.search(low)
        fire_scope = " ".join(scope_match.group(0).split()) if scope_match \
            else "пожар"
    else:
        fire_scope = ""
    terms = tuple(make_term(word) for word in best_words)
    kind = "description"
    if any(word in NUMBER_WORDS for word in features):
        kind = "number"
    elif any(word in COMPOSITION_WORDS for word in features):
        kind = "composition"
    elif features and all(word in PURPOSE_WORDS for word in features):
        kind = "purpose"
    elif any(word in PURPOSE_WORDS for word in features) and not any(
            word in COMPOSITION_WORDS for word in features):
        # «Для чего предназначен соединительный хомут и как он устроен»:
        # назначение и устройство — оба ищутся в описании объекта.
        kind = "purpose"
    return QuestionObject(terms=terms, head=terms[-1].word,
                          features=tuple(dict.fromkeys(features)), kind=kind,
                          modes=modes, fire_scope=fire_scope)


def _object_words(clause: str, mode_words: set[str],
                  after_action: bool = False) -> list[str]:
    """Слова объекта из одной части вопроса (без признаков и службы).

    Служебное слово заканчивает объект («масла при прогреве» → «масла»);
    глагол процедуры («опрессовать») в объект не входит. При
    ``after_action`` (глагол действия уже встречен) слова признака
    («выключатель») объектом остаются: в вопросе «куда ставится
    выключатель» выключатель — предмет ответа, а не признак.
    """
    words: list[str] = []
    tokens = _tokens(clause)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token in WH_WORDS or token in STOP_WORDS:
            if words:
                break
            continue
        if token in ACTION_WORDS:
            if words:
                break
            after_action = True
            continue
        if token in PROCEDURE_VERBS or token in VERB_WORDS:
            if words:
                break
            continue
        if token in mode_words:
            if words:
                break
            continue
        if token in ASPECT_WORDS and not after_action:
            if words:
                break
            continue
        if len(token) < 2 and not token.isdigit():
            continue
        words.append(token)
        if len(words) >= 3:
            break
    return words
