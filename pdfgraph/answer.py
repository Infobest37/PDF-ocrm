"""Build answers grounded in verbatim snippets from the knowledge graph.

Every answerer, including any future LLM-backed answerer, must pass its
citations through :func:`pdfgraph.verify.verify_citations` before the answer
is shown to a user.
"""

import logging
import os
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Protocol

from pdfgraph.page_kind import (
    PAGE_KIND_FOR_INTENT,
    classify_page,
    page_kind_absent_phrase,
    page_kind_label,
    page_kind_refusal_label,
    question_intent,
)
from pdfgraph.query import (
    SNIPPET_CHARS,
    Fragment,
    effective_search_mode,
    expand_continuations,
    search,
    techcard_missing_suffixes,
    techcard_query,
    techcard_section_more,
    vector_search,
)
from pdfgraph.techcard_card import (TechCard, collect_techcards,
                                    techcard_variant_rows)
from pdfgraph.norms import _PROC_WINDOW_RE
from pdfgraph.store import Store
from pdfgraph.textclean import clean_search_text
from pdfprepare.normalize import normalize_for_search

#: Stage-2 diagnostics: the question→branch→SQL→count chain is logged in
#: query.search/_by_fts and store.search_pages; here we log the verdict.
logger = logging.getLogger(__name__)


@dataclass
class Claim:
    """A displayed claim, evidence indexes, and optional citation text.

    ``text`` remains the verbatim evidence text used by citation verification.
    For a synthesized answer, ``answer_text`` carries the user-facing prose;
    this separation lets a paraphrase be displayed without weakening exact
    source-snippet verification.
    """

    text: str
    evidence: list[int]
    answer_text: str | None = None


@dataclass
class Answer:
    """A response, its claims, and the fragments offered as evidence.

    ``neighbors`` (Ф1.7) — окно соседних листов к топ-5: отдельный список
    ссылок ``{"document", "page", "label"}`` без цитат; в ранжирование,
    claims и проверку цитат не попадает.
    ``techcard_missing`` (Ф1.9) — запрошенные карты (номер с суффиксом),
    которых нет в руководствах базы: отдельный список строк «035.10.00e»
    без цитат; в ранжирование, claims и проверку цитат не попадает.
    ``techcard_more`` (Ф1.9б) — сколько карт раздела не попало в выдачу
    после лимита 10; подпись «ещё N карт раздела», не цитата.
    ``applicability_warning`` (Ф0.3в) — пометка «документ применим к
    бортам …; ваш борт не указан», когда борт из вопроса не входит в
    применимость документа-лидера; ответ при этом выдаётся как раньше.
    """

    question: str
    claims: list[Claim]
    fragments: list[Fragment]
    refusal: bool = False
    reason: str = ""
    clarification: dict | None = None
    #: К-21: вопрос-процедура про двигатель без имени книги — вместо ответа
    #: шаг выбора книги («decision»/«question»/«options»). Цитат и листов
    #: на этом шаге нет; ``clarification`` не заполняется: это отдельный
    #: исход, а не уточнение Ф1.4.
    engine_choice: dict | None = None
    neighbors: list[dict] = field(default_factory=list)
    techcard_missing: list[str] = field(default_factory=list)
    techcard_more: int = 0
    #: Ф2.5: карточки карт для отображения (по одной на запрошенный
    #: суффикс); в ранжирование, claims и проверку цитат не попадает.
    techcard: list[TechCard] = field(default_factory=list)
    #: К-68: карта с тем же номером живёт в нескольких книгах — варианты
    #: по одной строке на книгу. Строки-ссылки (книга, лист, наименование),
    #: не цитаты: claims и verify их не считают. Заполнены, когда карта
    #: есть больше чем в одной книге; ответ печатается с кодом 3.
    techcard_variants: list[dict] = field(default_factory=list)
    #: К-68: карты с близким номером — другая карта, не эта. Пометка
    #: «похожий номер», в основной список и счёт цитат не входит.
    techcard_similar: list[dict] = field(default_factory=list)
    applicability_warning: str = ""
    #: Ф2.10: статус «нормы не нашёл» для вопроса о параметре (давление,
    #: температура, …): где искал и что нашлось вместо нормы. Строка,
    #: не цитата — в claims, verify и проверку цитат не попадает.
    param_norm_missing: str = ""
    #: К-34: дословная строка шапки таблицы, под которой стоят числа нормы
    #: («Давление масла в редукторе, кгс/см²:»). Строка-ссылка на место
    #: нормы, не цитата: в claims и verify не попадает; нужна, чтобы ответ
    #: начинался с нормы, а не с процедуры листа.
    param_norm_hint: str = ""
    #: Ф1.29: состояние ответа по вопросу-значению — «full» (лидер
    #: имеет валидное окно нормы: был первым или поднят в топ),
    #: «mention» (валидного окна нет ни у кого из топ-10: лидер —
    #: лист с упоминанием параметра, честная фраза в
    #: ``param_norm_missing``), «» (вопрос не о параметре или отказ).
    answer_state: str = ""
    #: Д1б: честная пометка «Описания назначения не нашёл. Ближайшее — …»
    #: когда лидер ответа — каталог/титул/содержание. Строка-статус, не
    #: цитата; ответ при этом выдаётся, отказом не является.
    page_kind_missing: str = ""


class Answerer(Protocol):
    """An implementation that produces an answer from retrieved fragments."""

    def answer(self, question: str, fragments: list[Fragment]) -> Answer:
        """Answer ``question`` using only ``fragments``."""
        ...


class ExtractiveAnswerer:
    """Return up to ``max_claims`` verbatim fragment snippets."""

    def __init__(self, max_claims: int = 3):
        self.max_claims = max_claims

    def answer(self, question: str, fragments: list[Fragment]) -> Answer:
        claims = [
            Claim(text=fragment.snippet, evidence=[index])
            for index, fragment in enumerate(fragments[:self.max_claims])
        ]
        return Answer(question=question, claims=claims, fragments=fragments)


# --- Ф1.7: окно соседних листов ---------------------------------------------

#: Флаг окна соседних листов; читается при каждом вызове (без кэша),
#: как SPECIFICITY_WEIGHT_ENV в rag_fusion. Значения «0»/«false» отключают.
NEIGHBORS_ENV = "PDFGRAPH_NEIGHBORS"
#: Метка соседа «лист −1».
NEIGHBOR_LABEL_PREV = "предыдущий лист"
#: Метка соседа «лист +1»: продолжение не гарантируется.
NEIGHBOR_LABEL_NEXT = "следующий лист, возможно продолжение"


def neighbors_enabled() -> bool:
    """Окно соседей включено: PDFGRAPH_NEIGHBORS не равен 0/false."""
    return os.environ.get(NEIGHBORS_ENV, "").strip().lower() not in {
        "0", "false"}


def _page_exists(store: Store, document: str, page: int) -> bool:
    """Лист существует в документе (границы документа не переходить)."""
    row = store._connection.execute(
        "SELECT 1 FROM pages WHERE document = ? AND page = ?",
        (str(document), int(page))).fetchone()
    return row is not None


def _page_flagged(store: Store, document: str, page: int) -> bool:
    """Лист помечен needs_rescan или is_service — в соседи не брать."""
    row = store._connection.execute(
        "SELECT needs_rescan, is_service FROM pages "
        "WHERE document = ? AND page = ?",
        (str(document), int(page))).fetchone()
    if row is None:
        return True
    return bool(row[0]) or bool(row[1])


def collect_neighbors(store: Store, fragments: list[Fragment]) -> list[dict]:
    """Соседи листов топ-5: −1 и +1 того же документа, без цитат.

    Правила карточки Ф1.7: не больше двух на фрагмент; дубликаты не
    повторяются (в том числе листы самой выдачи); needs_rescan и
    is_service не берутся; за границы документа не переходить. Порядок
    основной выдачи не меняется — соседи живут отдельным списком.
    """
    if not fragments or not neighbors_enabled():
        return []
    # Дедупликация — против топ-5 (карточка Ф1.7: соседи строятся ОТ
    # топ-5; лист глубже топ-5, соседний к нему, остаётся соседом —
    # кейс e18 золотого набора) и против уже добавленных соседей.
    seen: set[tuple[str, int]] = {
        (fragment.document, fragment.page) for fragment in fragments[:5]}
    neighbors: list[dict] = []
    for fragment in fragments[:5]:
        document, page = fragment.document, fragment.page
        for offset, label in ((-1, NEIGHBOR_LABEL_PREV),
                              (1, NEIGHBOR_LABEL_NEXT)):
            candidate = page + offset
            if candidate < 1:
                continue
            key = (document, candidate)
            if key in seen:
                continue
            if not _page_exists(store, document, candidate):
                continue
            if _page_flagged(store, document, candidate):
                continue
            seen.add(key)
            neighbors.append({"document": document, "page": candidate,
                              "label": label})
    return neighbors


# --- Ф0.3в: применимость документов ------------------------------------------

#: Бортовой номер в вопросе — копия правила Ф0.3а
#: (pdfgraph/documents._SERIAL_RE; documents.py не импортируется).
_APPLICABILITY_SERIAL_RE = re.compile(
    r"(?<![0-9-])(?:2\d-\d{3}|2\d\d{3,4})(?![0-9-])")


def _documents_rows(store: Store) -> dict[str, dict] | None:
    """Строки documents {документ: {layer, scope, serials, …}} или None.

    None — таблицы нет (старые базы/фикстуры): поведение прежнее,
    отсутствие таблицы не глушится молча — пишется в лог.
    """
    try:
        rows = store._connection.execute(
            "SELECT document, layer, applicability_scope, "
            "applicability_serials, revision_no, revision_date "
            "FROM documents").fetchall()
        return {
            row[0]: {"layer": row[1], "scope": row[2], "serials": row[3],
                     "revision_no": row[4], "revision_date": row[5]}
            for row in rows}
    except (sqlite3.OperationalError, TypeError, AttributeError) as error:
        # Подделки store в тестах (Mock-connection) тоже означают «нет
        # данных»: поведение прежнее, отсутствие не глушится молча.
        logger.warning("documents table unavailable: %s", error)
        return None


def applicability_verdict(store: Store, question: str, fragments: list
                          ) -> tuple[str | None, str]:
    """Ф0.3в: (причина отказа | None, предупреждение) по борту вопроса.

    Отказ (п. 4 карточки): борт в вопросе есть, но в documents нет ни
    одного документа scope=all и ни одного scope=serials с этим бортом —
    «документации по борту N в базе нет». Предупреждение (п. 3): борт
    есть, лидер — документ scope=serials без этого борта, но отказ не
    сработал (есть базовые или подходящие serials) — ответ выдаётся с
    пометкой. Без борта в вопросе или без таблицы — (None, "").
    """
    rows = _documents_rows(store)
    if rows is None:
        return None, ""
    serials_q = sorted(set(_APPLICABILITY_SERIAL_RE.findall(question)))
    if not serials_q:
        return None, ""
    serial = serials_q[0]
    has_base = any(row["scope"] == "all" for row in rows.values())
    has_serial = any(
        row["scope"] == "serials" and serial in {
            part.strip() for part in (row["serials"] or "").split(",")}
        for row in rows.values())
    if not has_base and not has_serial:
        return f"документации по борту {serial} в базе нет", ""
    leader = fragments[0] if fragments else None
    leader_row = rows.get(leader.document) if leader else None
    if (leader_row and leader_row["scope"] == "serials"
            and serial not in {part.strip() for part in
                               (leader_row["serials"] or "").split(",")}):
        return None, (f"документ применим к бортам "
                      f"{leader_row['serials']}; ваш борт не указан")
    return None, ""


# --- Ф2.10: вопрос о параметре — норма с числом и единицей --------------------

#: Число (в т.ч. диапазон «12–16» и допуск «±0,5») перед единицей.
_PARAM_NUM = r"\d+(?:[.,]\d+)?(?:\s*[±–—-]\s*\d+(?:[.,]\d+)?)?"

#: Регэкспы «число + единица» по классам величины (п. 2 карточки Ф2.10);
#: единица — во 2-й группе, берётся с листа дословно, не додумывается.
#: Число необязательно: в корпусе норма часто стоит в шапке таблицы
#: («Давление масла в магистрали, кгс/см2») — числа в ячейках. Единица
#: класса на листе — «норма на листе есть» (безопасная сторона: меньше
#: ложных отказов); чужой узел отсекается исходом 3.
#: Замена знака ² у OCR: «кгс/см2», «кгс/см?», «кгс/см*», «кгс/см”»,
#: «кго/см?» (кгс→кго). Один символ-мусор после «см» допускается.
_PARAM_SM2 = r"[²*?.”\"'2]"

_PARAM_PRESSURE_RES = (
    re.compile(
        rf"(?:({_PARAM_NUM})\s*)?"
        rf"((?:кгс|кго|кг)\s*/\s*см\s*{_PARAM_SM2})"),
    re.compile(rf"(?:({_PARAM_NUM})\s*)?(МПа)"),
)
_PARAM_TEMP_RES = (re.compile(rf"(?:({_PARAM_NUM})\s*)?(°\s*[CС])"),)
_PARAM_MM_RES = (re.compile(rf"(?:({_PARAM_NUM})\s*)?(мм)(?![а-яё])"),)
_PARAM_TORQUE_RES = (
    re.compile(rf"(?:({_PARAM_NUM})\s*)?(Н\s*[·.]\s*м)"),
    re.compile(rf"(?:({_PARAM_NUM})\s*)?(Нм)(?![а-яё])"),
    # К-37.1: OCR слипает единицу момента — «9...10 кгсем (90...100 Нем)»
    # (живой л.176 Д-1697). Лишняя «е» между единицей и «м» — тот же класс
    # единицы; сама величина показывается с листа дословно.
    re.compile(rf"(?:({_PARAM_NUM})\s*)?(кгс\s*[·.]\s*м)"),
    re.compile(rf"(?:({_PARAM_NUM})\s*)?(кгс\s+м)(?![а-яё])"),
    re.compile(rf"(?:({_PARAM_NUM})\s*)?(кгсм)(?![а-яё])"),
    re.compile(rf"(?:({_PARAM_NUM})\s*)?(кгс\s+[еи]\s*м)(?![а-яё])"),
    re.compile(rf"(?:({_PARAM_NUM})\s*)?([нН]\s*[еи]\s*м)(?![а-яё])"),
)
#: Расход в корпусе и в «л/мин», и в «л/ч»/«л/час» (л. 38 РЭ1: «Не
#: более 0,3 л/ч»; л. 21 ВР-14: «Расход масла, л/час»).
_PARAM_FLOW_RES = (
    re.compile(rf"(?:({_PARAM_NUM})\s*)?(л\s*/\s*(?:мин|час|ч))(?![а-яё])"),)
_PARAM_ROT_RES = (re.compile(rf"(?:({_PARAM_NUM})\s*)?(об\s*/\s*мин)"),)
_PARAM_VOLT_RES = (
    re.compile(rf"(?:({_PARAM_NUM})\s*)?([ВB])(?![а-яёa-zA-Z])"),)
_PARAM_CURRENT_RES = (
    re.compile(rf"(?:({_PARAM_NUM})\s*)?([АA])(?![а-яёa-zA-Z])"),)

#: Стемы параметров в вопросе → (каноническое имя, регэкспы единиц).
#: «ток» — отдельно, по границам слова (не «поток», «электроток»).
_PARAM_STEMS: tuple[tuple[str, str, tuple[re.Pattern[str], ...]], ...] = (
    ("давлени", "давление", _PARAM_PRESSURE_RES),
    ("температур", "температура", _PARAM_TEMP_RES),
    ("зазор", "зазор", _PARAM_MM_RES),
    ("люфт", "люфт", _PARAM_MM_RES),
    ("момент затяжк", "момент затяжки", _PARAM_TORQUE_RES),
    ("расход", "расход", _PARAM_FLOW_RES),
    ("напряжени", "напряжение", _PARAM_VOLT_RES),
)
#: «обороты» как частота вращения — только формы мн. числа: «при полном
#: обороте ручки центровки» (ед.ч.) — не вопрос о параметре (золотой e07).
_PARAM_RPM_RE = re.compile(r"оборот(?:ы|ов|ам|ами|ах)(?![а-яё])")
_PARAM_CURRENT_RE = re.compile(r"(?<![а-яё])ток(?:а|у|е|ом|и)?(?![а-яё])")

#: Узел/система вопроса для исхода «число про другую систему»: стем →
#: (именительный для «не про …», винительный для «найдено про …»).
#: Список замкнутый: узла нет в списке — исход 3 не применяется
#: (безопасный недоотказ; слова вроде «каком» узлами не становятся).
_PARAM_SYSTEM_STEMS: tuple[tuple[str, str, str], ...] = (
    ("двигател", "двигатель", "двигатель"),
    ("гидросистем", "гидросистема", "гидросистему"),
    ("маслосистем", "маслосистема", "маслосистему"),
    ("топливн", "топливная система", "топливную систему"),
    ("пневмосистем", "пневмосистема", "пневмосистему"),
    ("электросистем", "электросистема", "электросистему"),
)


#: Вопросительное слово или «?» в конце — гейт срабатывания Ф2.10
#: (решение владельца от 2026-11-05): «минимальное давление масла» и
#: «Продолжение табл. 18 давление масла» — не вопросы о норме, правило
#: на них не срабатывает.
_PARAM_QWORD_RE = re.compile(
    r"(?<![а-яёa-z])(?:"
    r"как(?:ой|ая|ое|ие|ого|ому|им|ими|ую|их|ом)"
    r"|каков(?:а|о)?"
    r"|сколько"
    r"|чему"
    r"|(?:назови|укажи)(?:те)?"
    r")(?![а-яё])")


def _asks_for_value(question: str) -> bool:
    """Вопрос просит значение: вопросительное слово или «?» в конце."""
    return bool(_PARAM_QWORD_RE.search(question.lower())) \
        or question.rstrip().endswith("?")


def _param_question(question: str
                    ) -> tuple[str, tuple[re.Pattern[str], ...]] | None:
    """(имя параметра, регэкспы единиц) либо None — вопрос не о параметре.

    П. 1 карточки Ф2.10: слово параметра (давление, температура, зазор,
    момент затяжки, расход, обороты, напряжение, ток, люфт).
    """
    lowered = question.lower()
    if _PARAM_CURRENT_RE.search(lowered):
        return "ток", _PARAM_CURRENT_RES
    if _PARAM_RPM_RE.search(lowered):
        return "обороты", _PARAM_ROT_RES
    for stem, name, patterns in _PARAM_STEMS:
        if stem in lowered:
            return name, patterns
    return None


def _param_page_text(store: Store, document: str, page: int) -> str:
    """Полный текст листа; недоступен — пустая строка (правило молчит).

    Сниппет фрагмента обрезан SNIPPET_CHARS — единицы искать можно только
    по полному тексту листа (store.page_text).
    """
    try:
        return store.page_text(str(document), int(page)) or ""
    except (sqlite3.Error, TypeError, ValueError, AttributeError) as error:
        logger.warning("param_norm: текст листа %s:%s недоступен: %s",
                       document, page, error)
        return ""


#: К-34: на сколько листов ниже топ-3 ищется норма, если в топ-3 её нет.
PARAM_NORM_DEEP_LIMIT = 20

#: К-34: слова вопроса, которые не помогают отличить лист-норму: класс
#: параметра назван вопросом, служебные слова есть почти на любом листе.
_PARAM_WORDS = ("давление", "давления", "температура", "температуры",
                "момент", "расход", "зазор", "обороты", "напряжение", "ток",
                "какой", "какая", "какие", "каков", "каково", "сколько",
                "нормы", "норма", "норму", "чему", "укажите")


def _norm_question_words(question: str) -> list[str]:
    """Слова вопроса (длина ≥5), которые должен знать лист-норма.

    Параметр (давление/температура/…) и служебные слова выкидываются:
    вопрос «какие нормы давления масла в главном редукторе» оставляет
    «масла» и «главном» — их знает лист ВР-14 и не знает карточка дефекта
    про высотомер.
    """
    words: list[str] = []
    for word in re.findall(r"[а-яё]{5,}", question.lower()):
        if word in _PARAM_WORDS or word in words:
            continue
        words.append(word)
    return words


def _param_norm_deeper_hits(store: Store, question: str, param_name: str,
                            patterns: tuple[re.Pattern[str], ...],
                            fragments: list) -> list[tuple[int, str, str]]:
    """К-34: единица класса параметра глубже топ-3 — [(индекс, документ, лист)].

    Берутся только листы, которые знают слово вопроса глубже класса
    параметра (сравнение по началу: «редуктор» ↔ «редукторе»); иначе
    карточка дефекта со словом «давление» считалась бы нормой. Глубина —
    ``PARAM_NORM_DEEP_LIMIT`` листов ниже топ-3. Ничего не найдено — пустой
    список, отказ остаётся.
    """
    words = _norm_question_words(question)
    if not words:
        return []
    found: list[tuple[int, str, str]] = []
    stems = {word[:5] for word in words}
    start = 3  # топ-3 проверен выше
    for index, fragment in enumerate(fragments[start:start
                                              + PARAM_NORM_DEEP_LIMIT],
                                     start=start):
        text = _param_page_text(store, fragment.document, fragment.page)
        if not text:
            continue
        lowered = text.lower()
        if not any(stem in lowered for stem in stems):
            continue
        if any(pattern.search(text) for pattern in patterns):
            found.append((index, str(fragment.document or ""),
                          str(fragment.page)))
            break
    if found:
        logger.info("param_norm: норма «%s» найдена на листе-глубже %s л. %s",
                    param_name, found[0][1], found[0][2])
    return found


def _param_node_pages(store: Store, question: str, searched: list) -> list[int]:
    """К-49: листы топ-3, которые знают предмет вопроса (без единицы класса).

    Предмет — узел из замкнутого списка систем (``_PARAM_SYSTEM_STEMS``)
    либо слово вопроса длиной ≥4 букв, не входящее в служебный список
    ``_PARAM_WORDS``/``_COMPOSITION_WORDS`` (класс параметра и слова
    «входит/состоит/является» предметом узла не считаются). Лист знает
    предмет, если в его тексте есть основа хотя бы одного такого слова
    (сравнение по началу: «расходный» ↔ «расходного», «бак» ↔ «бака»).
    Живой случай: «Что входит в расходный бак?» — слово «расход» в нём
    имя бака, а не просьба о норме расхода; листы 231/244/236 знают
    «расходн» и «бак», слово «входит» на них отсутствует.
    """
    lowered = question.lower()
    stems = [stem for stem, _nom, _acc in _PARAM_SYSTEM_STEMS
             if stem in lowered]
    # Служебные слова и класс параметра вопрос назвал сам; предмет — слово
    # вопроса длиной ≥4 букв, которого нет в служебном списке.
    words = [word for word in re.findall(r"[а-яё]{4,}", lowered)
             if word not in _PARAM_WORDS and word not in _COMPOSITION_WORDS]
    if not stems and not words:
        return []
    found: list[int] = []
    for index, fragment in enumerate(searched):
        text = _param_page_text(store, fragment.document, fragment.page)
        if not text:
            continue
        page_lower = text.lower()
        if stems:
            if all(stem in page_lower for stem in stems):
                found.append(index)
            continue
        if any(word[:5] in page_lower for word in words):
            found.append(index)
    return found


#: К-49: вопрос о состав/назначении узла («что входит в …», «состоит из …»)
#: — ответ даёт цитата листа, числа параметра в нём может не быть вовсе.
_COMPOSITION_RE = re.compile(
    r"(?<![а-яё])что\s+(?:входит|включает|составляет|находится)|"
    r"(?<![а-яё])входит\s+в\s+(?<![а-яё])|"
    r"(?<![а-яё])(?:включает|состоит\s+из)(?![а-яё])")
#: К-49: вопрос прямо о норме параметра — правило состава не применяется,
#: даже если в нём есть «входит» (ловушка «какие нормы давления … входит»).
_PARAM_NORM_WORD_RE = re.compile(
    r"(?<![а-яё])(?:норм\w*|допустим\w*|значени\w*|величин\w*|"
    r"предел\w*|должн\w*|должен|должна|должно)(?![а-яё])")
#: К-49: служебные слова вопроса о составе — предметом узла не считаются
#: («что ВХОДИТ в бак»: слово «входит» на листе не встречается никогда).
_COMPOSITION_WORDS = frozenset({
    "входит", "входят", "входа", "входе", "включает", "включают",
    "состоит", "составляют", "находится", "находятся", "является",
    "относятся", "относится", "какие", "какой", "какая", "какое", "этого",
    "вертолета", "вертолёта", "можно"})


def _composition_question(question: str) -> bool:
    """К-49: вопрос о состав/назначении узла, а не о норме параметра.

    «Что входит в расходный бак?», «что входит в дублирующую
    гидросистему?» — ответ на такой вопрос цитата листа даёт, числа
    параметра в нём может не быть вовсе. Вопрос о норме («какие нормы
    давления …», «сколько масла …») — не состав.
    """
    lowered = question.lower()
    if _PARAM_NORM_WORD_RE.search(lowered):
        return False
    return bool(_COMPOSITION_RE.search(lowered))


def param_norm_verdict(store: Store, question: str, fragments: list) -> str:
    """Ф2.10: «нормы не нашёл» для вопроса о параметре; иначе пустая строка.

    Гейт срабатывания (решение владельца от 2026-11-05): в вопросе есть
    вопросительное слово (какой/каков/сколько/чему/назови/укажи) или «?»
    в конце — «минимальное давление масла» и «Продолжение табл. 18
    давление масла» не вопросы о норме, правило на них молчит.
    Интент «процедура»/«дефект» правилом не считается даже с «?» на
    конце (живой прогон 20.11.2026): «как проверить давление масла в
    двигателе?» — вопрос о порядке работы, а не о числе.

    На лидере и в топ-3 выдачи ищется единица класса параметра, по
    возможности с числом рядом (давление → кгс/см², кг/см², МПа;
    температура → °C; зазор/люфт → мм; момент затяжки → Н·м, кгс·м;
    расход → л/мин; обороты → об/мин; напряжение → В; ток → А). В корпусе
    норма часто стоит в шапке таблицы («Давление …, кгс/см2») — единица
    без числа рядом тоже считается «норма на листе есть»: безопасная
    сторона (меньше ложных отказов), чужой узел отсекается исходом 3.
    Три исхода (п. 3 карточки): единица класса есть и лист упоминает узел
    из вопроса → обычный ответ (пустая строка); единицы нет ни на одном
    листе → статус «нормы не нашёл» с перечнем листов и документов;
    единица есть, но узла из вопроса на этих листах нет → тот же статус
    с пометкой «найдено про …, не про …». Правило работает поверх готовой
    выдачи: поиск, гейты, verify и веса не затрагиваются. Текст ни одного
    листа недоступен — правило молчит (безопасный недоотказ).
    """
    detected = _param_question(question)
    if not detected or not fragments or not _asks_for_value(question):
        return ""
    # К-21 (живой прогон 20.11.2026): «как проверить давление масла в
    # двигателе?» — процедура; «?» на конце не делает её вопросом о норме.
    # Иначе канал норм отказывал на листах-техкартах, где нормы и не
    # должно быть («почему не держит давление масла?» — так же).
    if question_intent(question) in ("процедура", "дефект"):
        return ""
    param_name, patterns = detected
    searched = fragments[:3]
    pages_str = ", ".join(
        f"{fragment.document or '?'} л. {fragment.page}"
        for fragment in searched)
    docs = sorted({fragment.document for fragment in searched
                   if fragment.document})
    texts = {index: _param_page_text(store, fragment.document,
                                     fragment.page)
             for index, fragment in enumerate(searched)}
    if not any(texts.values()):
        return ""  # ни один лист не удалось проверить — не отказывать
    hits: list[tuple[int, str]] = []  # (индекс листа, единица с листа)
    for index, text in texts.items():
        if not text:
            continue
        for pattern in patterns:
            match = pattern.search(text)
            if match:
                hits.append((index, match.group(2)))
                break
    if not hits:
        # К-34: норма может стоять ниже топ-3 — выше неё в выдаче идут
        # карточки дефектов, где слово «давление» есть, а числа нет (живой
        # прогон 23.11.2026: «какие нормы давления масла в главном
        # редукторе» — таблица «Давление масла в редукторе, кгс/см”» на
        # л.20 ВР-14, шестым листом). Ищем единицу глубже, но только на
        # листе, который знает слова вопроса помимо параметра («главном»):
        # карточка дефекта нормой не становится. Глубина ограничена —
        # проверка не превращается в поиск по всей базе.
        # К-49 (Н-3): вопрос о состав/назначении, где слово параметра —
        # имя узла («Что входит в расходный бак?» → «расход»). Гейт молчит,
        # только если лист топ-3 знает предмет вопроса, а число с единицей
        # класса не нашлось ни на одном листе топ-3. Вопрос о норме
        # («какие нормы расхода», «каков максимальный расход») правилом не
        # считается — отказ остаётся прежним.
        if _composition_question(question):
            node_pages = _param_node_pages(store, question, searched)
            if node_pages:
                logger.info("Н-3 (К-49): %s — вопрос о состав/назначении "
                            "без нормы (лист л. %s), гейт молчит",
                            param_name, searched[node_pages[0]].page)
                return ""
        deeper = _param_norm_deeper_hits(store, question, param_name,
                                         patterns, fragments)
        if deeper:
            return ""
        status = (f"нормы не нашёл: искал на листах {pages_str}; "
                  f"нормы «{param_name}» (число с единицей) там нет")
        if docs:
            status += f"; документы: {', '.join(docs)}"
        return status
    # Исход 3: узел(ы) из вопроса не упомянуты ни на одном листе с числом.
    lowered = question.lower()
    wanted = [(stem, nom) for stem, nom, _acc in _PARAM_SYSTEM_STEMS
              if stem in lowered]
    # К-37.1: узел вне замкнутого списка («редуктор», «лапы») проверяется
    # словами вопроса — как в поиске нормы по листу: основа берётся в начале
    # слова и в падеже вопроса («редуктора» находят «редукторе»). Без этого
    # живой вопрос «какой момент затяжки на лапах редуктора ВР-14» получал
    # отказ на листе, где норма про этот же узел напечатана.
    # К-37.1: узел вне замкнутого списка («редуктор») проверяется словами
    # вопроса, если этот узел назван на листе с числом: «лапах» находят
    # «лапы» там же. Живой вопрос «какой момент затяжки на лапах редуктора
    # ВР-14» получал отказ на листе, где норма про этот же узел напечатана.
    # Проверка не ослаблена: листа, знающего узел вопроса, нет — ниже прежний
    # отказ.
    object_stems = [word[:5] for word in _norm_question_words(question)]
    for index, _unit in hits:
        page_lower = texts[index].lower()
        if all(stem in page_lower for stem, _nom in wanted):
            return ""  # число относится к узлу из вопроса — обычный ответ
        if object_stems and wanted and all(stem in page_lower
                                           for stem in object_stems):
            return ""
    hit_pages = ", ".join(
        f"{searched[index].document or '?'} л. {searched[index].page}"
        for index, _unit in hits)
    hit_text = " ".join(texts[index].lower() for index, _unit in hits)
    wanted_stems = {stem for stem, _nom in wanted}
    found = "другим узлом"
    for stem, _nom, acc in _PARAM_SYSTEM_STEMS:
        if stem not in wanted_stems and stem in hit_text:
            found = acc
            break
    wanted_str = " / ".join(nom for _stem, nom in wanted)
    return (f"нормы не нашёл: искал на листах {pages_str}; "
            f"на листах {hit_pages} есть {param_name} "
            f"({hits[0][1]} — единица с листа), но найдено про {found}, "
            f"не про {wanted_str}")


#: Ф1.29: честная фраза статуса «mention» — в ``param_norm_missing``
#: (строка-статус, не цитата; CLI и веб её уже печатают).
MENTION_NOTE_TEMPLATE = ("Найден лист с упоминанием {what}, "
                         "но числовое значение на нём не указано")


#: К-34 (шапка таблицы): строка подписи параметра заканчивается двоеточием
#: («Давление масла в редукторе, кгс/см²:»), а числа нормы стоят в
#: следующих строках — окно нормы Ф1.29 их не видит.
_TABLE_HEADER_TAIL_RE = re.compile(r":\s*$")
#: Единица измерения внутри шапки, перед двоеточием («…, кгс/см2:»).
_TABLE_HEADER_UNIT_RE = re.compile(
    r"кгс/см|кг/см|кгс\s*·\s*м|н\s*·\s*м|мпа|кпа|ата|кгс\b|мм\b|°c|%")
#: Сколько строк после шапки просматривать на число нормы.
TABLE_HEADER_LOOKAHEAD = 3
#: Наибольшая длина шапки таблицы (длиннее — это абзац, не шапка).
TABLE_HEADER_MAX = 140
#: Порог срабатывания сигнализации / граница запуска в строке —
#: не рабочая норма (живые случаи: e35 «при снижении в
#: маслосистеме избыточного давления до величины 2,5 кгс/см²» —
#: л.102 РЭ Д-1263 ч.3; p17 «запуск всу … при температуре масла
#: в маслобаке выше минус 40°c» — л.32 SafirPG).
_THRESHOLD_RE = re.compile(
    r"сигнал|срабатыва|снижени|повышени|уменьшени|увеличени|минус")
#: К-34: «параметры работы …», «проверка параметров …» — описание
#: процедуры, а не рабочая норма. Живой случай: л.75 «Параметры работы
#: редуктора на режиме малого газа: — давление масла не ниже 0,5
#: кгс/см²» — это норма ПРОГРЕВА при запуске, а не давление на режимах.
_PROC_NOTE_RE = re.compile(r"параметр\w*\s+(?:работ|проверк|контрол)")
#: К-34: подпись «… работы … на режиме» (л.75 «Параметры работы
#: редуктора на режиме малого газа») — описание режима, не таблица
#: эксплуатационных ограничений.
_WORK_NOTE_RE = re.compile(r"абот\w* \w+ на режиме")


#: К-37: предел длины предложения при поиске строки «глагол + значение».
#: Живой л.522: глагол «затяните» и значение «12...14 Н•м» разделены 46
#: символами («их моментом затяжки (…)»). Длинное предложение режется на
#: куски этого размера, чтобы глагол одной процедуры не засчитал число
#: следующей.
K37_SENTENCE_MAX = 400


def _k37_sentences(text: str) -> list[str]:
    """Предложения дословного текста листа (К-37), до 400 символов.

    Строки склеиваются через пробел и режутся по точке/точке с запятой с
    учётом сокращений («2.2», «кгс/см2») — границей считается знак с
    пробелом после него. Сверхдлинное предложение режется по ``;``
    и по :data:`K37_SENTENCE_MAX` — чтобы абзац инструкции не становился
    одним предложением, где глагол и число далеко друг от друга.
    """
    flat = " ".join(text.split())
    parts = re.split(r"(?<=[.;!?])\s+", flat)
    sentences: list[str] = []
    for part in parts:
        for chunk in re.split(r"\s*;\s*", part):
            chunk = chunk.strip()
            while len(chunk) > K37_SENTENCE_MAX:
                sentences.append(chunk[:K37_SENTENCE_MAX])
                chunk = chunk[K37_SENTENCE_MAX:]
            if chunk:
                sentences.append(chunk)
    return sentences


def _norm_sentences(text: str) -> list[str]:
    """Предложения: сквозной текст, точка/точка с запятой — граница.

    Строки таблиц режут норму на куски («Давление масла в редукторе,
    кгс/см”:» / «не менее 0,5»), поэтому продолжение шапки проверяется
    предложениями, а не строкой целиком (К-34).
    """
    flat = " ".join(text.lower().split())
    return [part.strip() for part in re.split(r"(?<=[.;])\s+", flat)
            if part.strip()]


def text_lines(text: str) -> list[str]:
    """Строки листа, сохранённые после чистки текста.

    Ф1.11 схлопывает все пробельные последовательности, включая переводы
    строк: у очищенного текста строк нет. Для правил, которые ищут шапку
    таблицы и её продолжение, переводы строк восстанавливаются по
    дословному тексту листа (К-34).
    """
    cleaned = clean_search_text(text)
    raw_lines = text.splitlines()
    if len(cleaned.splitlines()) >= len(raw_lines):
        return cleaned.splitlines()
    parts = cleaned.split(" ")
    lines: list[str] = []
    position = 0
    for raw in raw_lines:
        count = len(raw.split())
        if count <= 0:
            continue
        lines.append(" ".join(parts[position:position + count]))
        position += count
    if position < len(parts):
        lines.append(" ".join(parts[position:]))
    return lines or cleaned.splitlines()


def _is_table_header_line(line: str) -> bool:
    """Шапка таблицы: подпись параметра с единицей, строка кончается «:».

    Живой случай (К-34): «Давление масла в редукторе, кгс/см²:», ниже —
    строки режимов с числами. Шапкой считается только короткая (≤
    :data:`TABLE_HEADER_MAX`) строка без процедурных маркеров: иначе
    абзац инструкции с «давление … не ниже … кгс/см²:» стал бы нормой.
    """
    return (len(line) <= TABLE_HEADER_MAX
            and bool(_TABLE_HEADER_TAIL_RE.search(line))
            and bool(_TABLE_HEADER_UNIT_RE.search(line))
            and not _PROC_WINDOW_RE.search(line))


def _header_index_for(text: str, parameter_stem: str,
                      object_stems: list[str]) -> int:
    """Номер строки шапки таблицы с нормой или −1 (К-34).

    Живой случай: л.20 Редуктора ВР-14 РЭ —
    «Давление масла в редукторе, кгс/см”:», ниже «— Ha режиме малого
    газа», «3,5+0,5», «не менее 0,5». Окно нормы (:func:`_valid_windows`)
    числа не видит: единица стоит в шапке, а число строкой ниже.
    Условия те же, что у табличной нормы: название параметра с границей
    слова, главный объектный стем вопроса в шапке, нет процедурных и
    пороговых маркеров в шапке и её продолжении, число — в пределах
    :data:`TABLE_HEADER_LOOKAHEAD` строк.
    """
    if not parameter_stem or not object_stems:
        return -1
    param_word_re = re.compile(r"(?:^|[^а-яё])" + re.escape(parameter_stem))
    lines = [line.strip().lower() for line in text_lines(text)]
    for index, line in enumerate(lines):
        if not line or not param_word_re.search(line):
            continue
        if not _is_table_header_line(line):
            continue
        if object_stems[0] not in line:
            continue
        tail = " ".join(part for part in lines[index + 1:
                                             index + 1 + TABLE_HEADER_LOOKAHEAD]
                        if part)
        if _THRESHOLD_RE.search(line) or _THRESHOLD_RE.search(tail):
            continue
        #: Шапка и её продолжение одной фразой: маркер процедуры, стоящий
        #: в шапке или в первых строках под ней, отбрасывает кандидата —
        #: как и в окне нормы Ф1.29.
        joined = line + " " + tail
        if _PROC_WINDOW_RE.search(joined):
            continue
        if any(re.search(r"\d", part) for part in _norm_sentences(joined)):
            return index
    return -1


def _header_hint_for(text: str, parameter_stem: str,
                     object_stems: list[str]) -> str:
    """К-34: дословная строка шапки таблицы нормы по тексту листа."""
    index = _header_index_for(text, parameter_stem, object_stems)
    if index < 0:
        return ""
    raw_lines = text.splitlines()
    if index < len(raw_lines):
        return raw_lines[index].strip()
    return text_lines(text)[index].strip()


def _norm_line_hint_for(store: Store, fragment: Fragment, parameter: str,
                        object_stems: list[str]) -> str:
    """К-34/К-37.1: дословная строка нормы на листе лидера.

    К-37.1: сначала — строка нормы («глагол нормирования + значение»,
    :func:`pdfgraph.k37_norms.norm_line_of`), причём выбирается та, где назван
    объект вопроса. Живой л.424 кн. 4: окно выдаёт «Момент затяжки болтов
    (90±8) кгс•м», а норма про лапы — «Гайки затягиваются моментом 9...10
    кгс•м (90...100 Н•м)». Строки нормы на листе нет — прежнее правило
    шапки таблицы (К-34). Возвращается кусок ЛИСТА дословно; пустая строка —
    ни нормы, ни шапки.
    """
    from pdfgraph.k37_norms import norm_line_of

    try:
        text = store.page_text(fragment.document, fragment.page)
    except (sqlite3.Error, TypeError, ValueError, AttributeError):
        return ""
    if not text:
        return ""
    line = norm_line_of(text, parameter, object_stems)
    if line:
        return line
    return _header_hint_for(text, parameter, object_stems)


def _mention_note(question: str, parameter: str) -> str:
    """Честная фраза «mention»: кого упомянули, значения нет.

    «Что» — обозначение техники из исходного вопроса (первый токен
    с цифрой, исходный регистр), иначе имя параметра; без конкретики
    — «узла».
    """
    designator = next(iter(re.findall(
        r"[A-Za-zА-Яа-яЁё0-9-]*\d[A-Za-zА-Яа-яЁё0-9-]*", question)), "")
    what = designator or parameter or "узла"
    return MENTION_NOTE_TEMPLATE.format(what=what)


# --- Д1б: интент вопроса ↔ тип листа ---------------------------------------

#: Вопрос уточнения для неполного вопроса (типы листов вместо темы).
PAGE_KIND_CLARIFY_QUESTION = "Уточните, что именно нужно найти:"
#: Последний вариант уточнения — отказ от предложенных типов.
PAGE_KIND_CLARIFY_NONE = "▸ Ни один не подходит — уточнить вопрос"
#: Служебные типы в уточнении не предлагаются.
PAGE_KIND_CLARIFY_SKIP = ("", "blank", "service", "other")
#: Сколько разных типов листов показывать в уточнении (3–5).
PAGE_KIND_CLARIFY_MIN = 3
PAGE_KIND_CLARIFY_MAX = 5
#: Сколько верхних фрагментов рассматривает вердикт типа листа.
PAGE_KIND_TOP_FRAGMENTS = 10
#: Типы, которые не могут быть лидером ответа о назначении (Д1б).
PAGE_KIND_FORBIDDEN_LEADER = ("catalog", "title", "contents")

# --- К74: лист-обрывок -----------------------------------------------------

#: К74: верхняя граница длины листа-обрывка (замер этапа 1,
#: ``reports/leader_garbage_k74.md``). Одна длина не режет: чистые строки
#: таблиц дефектов — 124–290 знаков. Мусорный л.39 Каталога кн.1 — 170.
SHREDDED_MAX_CHARS = 300
#: К74: порог доли обрывков (токены из 1–2 букв) среди буквенных токенов.
#: Замер: у разрушенного л.39 frag 0.50, у чистых коротких faults 0.12–0.38.
SHREDDED_FRAG_SHARE = 0.5


def is_shredded_page(text: str) -> bool:
    """К74: лист-обрывок — короткий и почти весь из обрывков OCR.

    Правило замера этапа 1: ``len(text) < :data:`SHREDDED_MAX_CHARS``` и
    ``rescan_features(text)["frag_share"] >= :data:`SHREDDED_FRAG_SHARE```.
    Метрика — существующая :func:`pdfprepare.quality.rescan_features`
    (калибровка 29.10, ловит 115 листов = 0,84 % корпуса); своей копии
    логики не заводим. Готовый :func:`pdfprepare.quality.rescan_component`
    здесь не годится: его порог frag ≥ 0.85 мусорный л.39 (0.50) пропускает.

    Пустой текст обрывком НЕ считается: пустой лист — граница раздела, это
    не дефект скана (``.clinerules`` §4). Длинный лист с обрывками тоже не
    обрывок: у деревьев SAFIR и эталона Д10 frag доходит до 0.24–0.27, но
    текст цельный и читается.
    """
    if not text:
        return False
    if len(text) >= SHREDDED_MAX_CHARS:
        return False
    from pdfprepare.quality import rescan_features

    return rescan_features(text)["frag_share"] >= SHREDDED_FRAG_SHARE


def _page_is_shredded(store: Store, fragment: object) -> bool:
    """К74: текст листа фрагмента — обрывок; недоступный текст — нет.

    Ошибка чтения листа не повод двигать порядок выдачи: правило молчит
    (безопасная сторона, как в :func:`_fragment_page_kind`).
    """
    document = str(getattr(fragment, "document", "") or "")
    page = getattr(fragment, "page", None)
    if not document or page is None:
        return False
    try:
        text = store.page_text(document, int(page))
    except (sqlite3.Error, TypeError, ValueError, AttributeError) as error:
        logger.warning("К74: текст листа %s:%s недоступен: %s",
                       document, page, error)
        return False
    return is_shredded_page(text or "")


def demote_shredded_leader(store: Store, fragments: list
                           ) -> list:
    """К74: лист-обрывок не может быть лидером ответа.

    Лидер-обрывок уходит в конец списка; лидером становится следующий
    содержательный фрагмент. Состав выдачи, ``snippet`` и ``score``
    не меняются — двигается только порядок. Все листы обрывки (или
    лидер не обрывок) — список возвращается тем же объектом, поведение
    прежнее: правила решают, спускать некого.

    Лист-обрывок из выдачи НЕ удаляется: он остаётся в списке листов и
    в соседях (``collect_neighbors``), запрет только на лидерство и на
    пул модели (:func:`pdfgraph.rag_fusion.formulate_answer`).
    """
    if len(fragments) < 2 or not _page_is_shredded(store, fragments[0]):
        return fragments
    content = [fragment for fragment in fragments[1:]
               if not _page_is_shredded(store, fragment)]
    if not content:
        return fragments
    rest = [fragment for fragment in fragments[1:] if fragment not in content]
    return content + rest + [fragments[0]]


@dataclass
class PageKindOutcome:
    """Итог вердикта «интент ↔ тип листа» (Д1б).

    ``decision`` — ``"ok"`` (ответ не меняется), ``"promote"`` (нужный
    тип найден в топ-10, лист поднят), ``"refuse"`` (нужного типа нет)
    или ``"clarify"`` (неполный вопрос). ``fragments`` — выдача в новом
    порядке; ``clarification`` заполнен только для ``clarify``.
    """

    decision: str = "ok"
    intent: str = ""
    fragments: list = field(default_factory=list)
    reason: str = ""
    clarification: dict | None = None


def _fragment_page_kind(store: Store, fragment: object) -> str:
    """Тип листа фрагмента; пустая разметка — классификатор по тексту.

    Читает ``pages.page_kind`` (Д1а). Если база не размечена, тип
    восстанавливается из полного текста листа; недоступный текст —
    пустая строка (правило молчит, безопасная сторона).
    """
    document = str(getattr(fragment, "document", "") or "")
    page = getattr(fragment, "page", None)
    if not document or page is None:
        return ""
    try:
        kind = store.page_kind(document, int(page))
    except (sqlite3.Error, TypeError, ValueError, AttributeError) as error:
        logger.warning("page_kind: тип листа %s:%s недоступен: %s",
                       document, page, error)
        return ""
    if kind:
        return kind
    text = _param_page_text(store, document, int(page))
    if not text:
        return ""
    # Неразмеченная база: «other» у синтетического текста — не метка, а
    # отсутствие маркера. Неизвестный тип не участвует в отказе Д1б.
    classified = classify_page(text)
    return "" if classified in ("other", "") else classified


def _page_kind_marked(store: Store) -> bool:
    """Размечена ли база типами листов (Д1а).

    Без ``--write`` колонка ``pages.page_kind`` пуста: Д1б не должен
    менять прежнее поведение такой базы. Ошибка/подделка store — «нет
    разметки» с записью в лог.
    """
    try:
        row = store._connection.execute(
            "SELECT 1 FROM pages WHERE page_kind <> '' LIMIT 1").fetchone()
    except (sqlite3.Error, AttributeError, TypeError) as error:
        logger.warning("page_kind: разметка базы недоступна: %s", error)
        return False
    return row is not None


def _page_kind_in_corpus(store: Store, kinds: tuple[str, ...]) -> bool:
    """Есть ли в базе хоть один лист одного из ``kinds``.

    Сначала — по колонке ``pages.page_kind`` (Д1а). Если совпадений нет,
    листы с пустой разметкой проверяются классификатором: старая база
    без ``--write`` не должна давать ложный отказ «в базе нет».
    Ошибка SQLite — безопасная сторона (True: не отказывать по типу).
    """
    if not kinds:
        return False
    placeholders = ", ".join("?" for _ in kinds)
    try:
        row = store._connection.execute(
            f"SELECT 1 FROM pages WHERE page_kind IN ({placeholders}) "
            "LIMIT 1",
            tuple(kinds),
        ).fetchone()
        if row is not None:
            return True
        rows = store._connection.execute(
            "SELECT document, page FROM pages "
            "WHERE page_kind = '' OR page_kind IS NULL").fetchall()
    except sqlite3.Error as error:
        logger.warning("page_kind: корпус недоступен: %s", error)
        return True
    for document, page in rows:
        text = _param_page_text(store, document, int(page))
        if text and classify_page(text) in kinds:
            return True
    return False


def _nearest_kind(kinds: list[str]) -> tuple[str, int]:
    """Ближайший содержательный тип в выдаче и его индекс.

    Лидер без метки или служебного типа пропускается: инженеру полезнее
    «Ближайшее — технологическая карта, лист 2», чем «прочее, лист 1».
    """
    for index, kind in enumerate(kinds):
        if kind and kind not in ("blank", "service"):
            return kind, index
    return "other", 0


def _page_kind_clarify_options(store: Store, fragments: list
                               ) -> tuple[list[str], list[dict]]:
    """Варианты уточнения по типам листов: (выбранные типы, options).

    Группировка по ``page_kind`` верхних фрагментов, порядок — по сумме
    весов; служебные типы (пусто, blank, service, other) не предлагаются.
    Последний вариант — «Ни один не подходит» без ``fragment_ids``.
    """
    groups: dict[str, dict] = {}
    order: list[str] = []
    for index, fragment in enumerate(fragments[:PAGE_KIND_TOP_FRAGMENTS]):
        kind = _fragment_page_kind(store, fragment)
        if kind in PAGE_KIND_CLARIFY_SKIP:
            continue
        if kind not in groups:
            groups[kind] = {"ids": [], "score": 0.0}
            order.append(kind)
        groups[kind]["ids"].append(index)
        groups[kind]["score"] += float(
            getattr(fragment, "score", 0.0) or 0.0)
    ranked = sorted(enumerate(order),
                    key=lambda item: (-groups[item[1]]["score"], item[0]))
    chosen = [kind for _, kind in ranked[:PAGE_KIND_CLARIFY_MAX]]
    options = [
        {
            "id": str(position),
            "label": page_kind_label(kind),
            "fragment_ids": list(groups[kind]["ids"]),
            "query_terms": [],
        }
        for position, kind in enumerate(chosen, start=1)
    ]
    options.append({
        "id": str(len(options) + 1),
        "label": PAGE_KIND_CLARIFY_NONE,
        "fragment_ids": [],
        "query_terms": [],
    })
    return chosen, options


def page_kind_verdict(store: Store, question: str, fragments: list
                      ) -> PageKindOutcome:
    """Д1б: сверить интент вопроса с типом листа в готовой выдаче.

    Порядок решений детерминированный, без модели:

    1. пустая выдача или интент не определён — ответ не меняется;
    2. ``неполный`` — уточнение по типам листов (3–5 вариантов и
       «Ни один не подходит»); меньше трёх разных типов — нечем
       уточнять, ответ не меняется;
    3. лидер нужного типа — ответ не меняется;
    4. нужный тип есть в топ-10 — лист поднимается (``promote``);
    5. для ``обозначение`` каталог ищется прямо по листам-каталогам
       (:mod:`pdfgraph.catalog`): нашлось — лист каталога становится
       лидером, нет — отказ «в каталоге не нашёл»;
    6. нужного типа в топ-10 нет, но он есть в корпусе — отказ
       «… в найденных листах нет. Ближайшее — <тип>, лист N»;
    7. нужного типа в корпусе нет вовсе — отказ «… в базе нет».

    Поиск, гейты Ф1.3б/Ф1.4, веса и проверка цитат не затрагиваются:
    решение принимается поверх собранной выдачи. Пустой ``page_kind``
    восстанавливается классификатором по тексту листа.
    """
    intent = question_intent(question)
    if not fragments or not intent:
        return PageKindOutcome("ok", intent, list(fragments))
    if not hasattr(store, "page_kind") or not _page_kind_marked(store):
        return PageKindOutcome("ok", intent, list(fragments))
    if intent == "неполный":
        chosen, options = _page_kind_clarify_options(store, fragments)
        if len(chosen) < PAGE_KIND_CLARIFY_MIN:
            return PageKindOutcome("ok", intent, list(fragments))
        reason = "вопрос неполный: " + ", ".join(
            page_kind_label(kind) for kind in chosen)
        return PageKindOutcome(
            "clarify", intent, list(fragments)[:PAGE_KIND_TOP_FRAGMENTS],
            reason,
            {
                "decision": "clarify",
                "question": PAGE_KIND_CLARIFY_QUESTION,
                "reason": reason,
                "options": options,
            },
        )
    allowed = PAGE_KIND_FOR_INTENT.get(intent)
    if not allowed:
        return PageKindOutcome("ok", intent, list(fragments))
    kinds = [_fragment_page_kind(store, fragment) for fragment in fragments]
    if intent == "обозначение":
        # Каталог: ищем деталь прямо по листам-каталогам и берём дословный
        # срез строки обозначения (окно поиска часто режет имя и номер).
        from pdfgraph.catalog import catalog_fragment, lookup_catalog
        lookup = lookup_catalog(store, question)
        if lookup.found:
            fragment = catalog_fragment(store, lookup)
            rest = [candidate for candidate in fragments
                    if (candidate.document, candidate.page)
                    != (lookup.document, lookup.page)]
            reason = (f"каталог: лист {lookup.page}, "
                      f"обозначение {lookup.designator or '—'}")
            return PageKindOutcome("promote", intent,
                                   [fragment] + rest, reason)
        from pdfgraph.page_kind import extract_designator
        if extract_designator(question):
            # Строгий номер/стандарт — поисковый ключ по всему корпусу:
            # деталь может жить в техкарте или таблице, не в каталоге.
            return PageKindOutcome("ok", intent, list(fragments))
        return PageKindOutcome("refuse", intent, list(fragments),
                               "в каталоге не нашёл")
    if kinds and kinds[0] in allowed:
        return PageKindOutcome("ok", intent, list(fragments))
    if intent == "значение":
        # У значения три допустимых типа, и лидер-значение уже выбран
        # Ф1.29; норму проверяет Ф2.10. Не переставляем выдачу ради
        # «первого подходящего» типа и отказываем только тогда, когда
        # ни одного такого типа в корпусе нет.
        if any(kind in allowed for kind in kinds):
            return PageKindOutcome("ok", intent, list(fragments))
        if _page_kind_in_corpus(store, allowed):
            return PageKindOutcome("ok", intent, list(fragments))
        labels = ", ".join(page_kind_refusal_label(kind) for kind in allowed)
        return PageKindOutcome(
            "refuse", intent, list(fragments),
            f"листов типа {labels} в базе нет")
    if any(not kind for kind in kinds):
        # Неразмеченная база: тип части листов неизвестен — правило молчит,
        # поведение прежнее (отказ по типу требует положительной метки).
        return PageKindOutcome("ok", intent, list(fragments))
    if intent == "назначение":
        # Решение владельца (Д1б): каталог, титул и содержание не могут
        # быть лидером ответа о назначении. Если подходящего листа нет,
        # показываем найденное с явной пометкой — это не пустой отказ.
        leader_kind = kinds[0] if kinds else ""
        if leader_kind not in PAGE_KIND_FORBIDDEN_LEADER:
            # Лидер не запрещён: показываем что нашли, без перестановки.
            if _page_kind_in_corpus(store, allowed):
                return PageKindOutcome("ok", intent, list(fragments))
            labels = ", ".join(
                page_kind_refusal_label(kind) for kind in allowed)
            return PageKindOutcome("refuse", intent, list(fragments),
                                   f"листов типа {labels} в базе нет")
        for index, kind in enumerate(kinds):
            if kind in allowed:
                # К74: лист-обрывок в лидеры не поднимается — берём
                # следующий содержательный того же типа.
                if _page_is_shredded(store, fragments[index]):
                    continue
                promoted = [fragments[index]] + [
                    fragment for position, fragment
                    in enumerate(fragments) if position != index]
                reason = (f"лидер не того типа: поднят лист "
                          f"{fragments[index].page} "
                          f"({page_kind_label(kind)})")
                return PageKindOutcome("promote", intent, promoted, reason)
        if not _page_kind_in_corpus(store, allowed):
            labels = ", ".join(
                page_kind_refusal_label(kind) for kind in allowed)
            return PageKindOutcome("refuse", intent, list(fragments),
                                   f"листов типа {labels} в базе нет")
        nearest_kind, nearest_index = _nearest_kind(kinds)
        nearest_page = getattr(fragments[nearest_index], "page", "?")
        note = (f"Описания назначения не нашёл. Ближайшее — "
                f"{page_kind_refusal_label(nearest_kind)}, "
                f"лист {nearest_page}")
        return PageKindOutcome("annotate", intent, list(fragments), note)
    for index, kind in enumerate(kinds):
        if kind in allowed:
            # К74: лист-обрывок в лидеры не поднимается (см. выше).
            if _page_is_shredded(store, fragments[index]):
                continue
            promoted = [fragments[index]] + [
                fragment for position, fragment in enumerate(fragments)
                if position != index]
            reason = (f"лидер не того типа: поднят лист "
                      f"{fragments[index].page} ({page_kind_label(kind)})")
            return PageKindOutcome("promote", intent, promoted, reason)
    # Процедура/дефект/поиск карты/назначение: тип есть в корпусе —
    # показываем то, что нашли (без отказа); отказ — только когда типа
    # нет вовсе.
    if _page_kind_in_corpus(store, allowed):
        return PageKindOutcome("ok", intent, list(fragments))
    labels = ", ".join(page_kind_refusal_label(kind) for kind in allowed)
    return PageKindOutcome("refuse", intent, list(fragments),
                           f"листов типа {labels} в базе нет")


def _apply_page_kind_promotion(answer: Answer, fragments: list) -> None:
    """Переставить выдачу и claims под поднятый лист (Д1б).

    ``Claim.evidence`` пересчитывается по старому порядку фрагментов.
    Если старый фрагмент заменён фрагментом того же листа (каталожный
    срез вместо окна поиска), evidence переезжает по (документ, лист),
    а дословный текст цитаты заменяется новым срезом того же листа.
    Экстрактивные claims сортируются по новому индексу, чтобы первый
    claim соответствовал лидеру; синтезированные claims (у них заполнен
    ``answer_text``) не переставляются — прозу двигать нельзя, evidence
    лишь пересчитывается.
    """
    old = answer.fragments
    index_map: dict[int, int] = {}
    for new_index, fragment in enumerate(fragments):
        for old_index, candidate in enumerate(old):
            if candidate is fragment:
                index_map[old_index] = new_index
                break
    by_location: dict[tuple[str, int], int] = {}
    for new_index, fragment in enumerate(fragments):
        by_location.setdefault((fragment.document, fragment.page), new_index)
    for claim in answer.claims:
        remapped: list[int] = []
        for index in claim.evidence:
            new_index = index_map.get(index)
            if new_index is None and 0 <= index < len(old):
                new_index = by_location.get(
                    (old[index].document, old[index].page))
            if new_index is not None:
                remapped.append(new_index)
        claim.evidence = remapped
    answer.fragments = fragments
    if not any(claim.answer_text for claim in answer.claims):
        # Цитата с того же листа, но из прежнего окна поиска: показываем
        # новый дословный срез (каталожную строку обозначения).
        for claim in answer.claims:
            if not claim.evidence:
                continue
            fragment = fragments[claim.evidence[0]]
            if (fragment.kind == "catalog" and claim.text
                    and claim.text not in fragment.snippet):
                claim.text = fragment.snippet
        # Поднятый лист обязан иметь claim: иначе первая цитата ответа
        # осталась бы от прежнего лидера.
        if not any(0 in claim.evidence for claim in answer.claims):
            answer.claims.insert(
                0, Claim(text=fragments[0].snippet, evidence=[0]))
        answer.claims.sort(
            key=lambda claim: min(claim.evidence) if claim.evidence
            else 1 << 30)
        del answer.claims[3:]


def _value_leader_state(store: Store, question: str,
                        fragments: list[Fragment],
                        ) -> tuple[list[Fragment], str, str]:
    """Ф1.29: лидер ответа — лист со значением, не с упоминанием.

    Гейт — :func:`pdfgraph.norms.is_value_question` (вопрос-значение
    с параметром из словаря норм; «высота», «износ», «толщина»,
    «натяг» там есть, в отличие от словаря Ф2.10 — поэтому не
    ``_param_question``). Значение на листе — два уровня (решение
    владельца Ф1.29 от 2026-11-10: свободное «окно значения» убрано —
    на e35 оно признавало значением 1,25 кгс/см² противодавления на
    листе про температуру масла, ложный ответ хуже отказа):

    - ПОЛНОЕ окно нормы — :func:`pdfgraph.norms._valid_windows`:
      объект вопроса в окне, число с единицей, нормативная
      конструкция, нет процедурного маркера.
    - ТАБЛИЧНАЯ НОРМА — только если полного окна нет: в ОДНОЙ строке
      исходного текста (строки таблицы, :func:`str.splitlines`)
      стоят название параметра (с границей слова — «противодавления»
      не считается «давлением»), число с единицей и объектные основы
      вопроса; строка короткая (≤ :data:`TABULAR_LINE_MAX`) и без
      процедурных маркеров. Случай «давление 155 кгс/см²» в шапке
      таблицы без словесной конструкции.

    Объектные основы вопроса обязаны быть в окне/строке — окно «про
    другой объект» отсекается; дизайнаторы техники в окне не
    требуются (на листе с нормой их как раз нет — это суть
    подстановки Ф1.32).

    Возвращает (фрагменты, состояние, фраза-статус): у лидера полное
    окно или табличная норма → список прежний и ``"full"``; у кого-то
    из позиций 2–10 (сначала ищется полное окно, потом табличная
    норма) → он поднимается на первое место (остальные — в прежнем
    порядке) и ``"full"``; значения нет ни у кого → список прежний,
    ``"mention"`` и честная фраза :func:`_mention_note`. Не
    вопрос-значение или пустая выдача → (список, ``""``, ``""``) —
    поведение прежнее. Поиск, гейты, verify и веса слияния не
    затрагиваются: перестановка происходит ПОСЛЕ гейтов
    отказа/уточнения и отсечения по ``min_score``.
    """
    from pdfgraph.norms import (_NUMBER_BEFORE, _PARAMETERS, _PROC_WINDOW_RE,
                                _stem, _unit_regex, _valid_windows,
                                WINDOW_BACK, WINDOW_FORWARD,
                                WINDOW_OBJECT_EXT)
    from pdfgraph.norms import is_value_question
    from pdfgraph.textclean import clean_search_text
    from pdfgraph.k37_norms import norm_line as k37_norm_line

    # Ф1.32-связка: если подстановка алиаса сработала, объектные основы
    # берутся из РАСШИРЕННОГО вопроса — расшифровка («электродвигатель
    # вентилятора…») отличает лист со значением по этому узлу от листа
    # со значением по другому объекту с тем же параметром (живой
    # случай: щётки генераторов л.568 против щёток электродвигателя
    # л.64 при вопросе про МВ-1200). Без подстановки — исходный вопрос.
    from pdfgraph.terms import effective_terms_enabled, expand_question
    expanded = ""
    if effective_terms_enabled():
        expanded = expand_question(question) or ""
    target = expanded or question
    ok, parameter, objects = is_value_question(target)
    if not ok or not fragments:
        return fragments, "", ""
    parameter_stem = _PARAMETERS.get(parameter, "")
    if not parameter_stem:
        # Параметра из словаря норм в вопросе нет: правило «лидер —
        # лист со значением» не применяется (иначе «какой»-маркер
        # без параметра даёт ложные перестановки на процедурах и
        # «какой элемент»-вопросах — подтверждено аудитом Ф1.29).
        return fragments, "", ""
    object_stems = [
        (_stem(normalize_for_search(word))
         if not word.isdigit() and "-" not in word else word)
        for word in objects
    ]
    anchor = parameter_stem
    #: К-34: те же объектные стемы для правила шапки таблицы.
    anchor_parameter = parameter_stem
    question_object_stems = object_stems
    #: Латинские двойники в символьных классах единиц: OCR часто даёт
    #: «+160 °c» с латинской c (0x63), а словарь единиц norms.py знает
    #: только кириллическую «с» — живые случаи p17 (л.38 ТВ3-117) и
    #: p19 (л.40 SafirPG), нормы температуры без единицы не находились
    #: вовсе. Классы вида «[сс]» расширяются до «[ссcc]»; диапазоны
    #: («[а-яё]») и символы («[2²?]») не трогаются. norms.py не
    #: правится (карточка Ф1.29).
    _LATIN_DUPES = str.maketrans("саеорхувкмнт", "caeorpybkmht")

    def _latinize(match: re.Match) -> str:
        """Расширить символьный класс единиц латинскими двойниками."""
        return "[" + match.group(1) + match.group(1).translate(_LATIN_DUPES) \
            + "]"

    unit_src_latin = re.sub(r"\[([а-яё]+)\]", _latinize,
                            _unit_regex(parameter_stem))
    unit_re = re.compile(_NUMBER_BEFORE + "(" + unit_src_latin + ")")
    # Стемы расшифровки (Ф1.29 + Ф1.32): слова расширенного вопроса,
    # которых нет в исходном («электродвигатель», «вентилятор», …),
    # обязаны присутствовать на ЛИСТЕ-кандидате. Без этого общий
    # объектный стем вопроса («щеток») признаёт валидными окна
    # листов других узлов с тем же параметром (живой случай: щётки
    # генераторов л.568 и преобразователя ПТ-200Ц л.116 при вопросе
    # про щётки МВ-1200). На листе с нормой расшифровка может стоять
    # далеко от окна («Замена щеток электродвигателя…» выше нормы
    # л.64) — поэтому проверка по всему листу, не по окну.
    substitute_stems: set[str] = set()
    if expanded:
        expanded_tokens = set(normalize_for_search(expanded).split())
        original_tokens = set(normalize_for_search(question).split())
        substitute_stems = {
            (_stem(token) if not token.isdigit() and "-" not in token
             else token)
            for token in expanded_tokens - original_tokens
            if len(token) >= 4
        }

    #: Максимальная длина строки, считающейся строкой таблицы
    #: (карточка Ф1.29: «только в табличном контексте, не в
    #: произвольном тексте»).
    TABULAR_LINE_MAX = 120
    # Название параметра с границей слова: «противодавления» не
    # считается «давлением» (живой случай e35 — лист 589).
    param_word_re = re.compile(r"(?:^|[^а-яё])" + re.escape(anchor))

    def _tabular_norm(text: str) -> bool:
        """Число с единицей в строке параметра или следующей строке.

        Форматы таблиц: «давление 155 кгс/см²» — параметр и значение
        в одной строке; «2.3.14. температура масла на выходе…:» +
        «максимальная на стоянке +160 °c» — значение на СЛЕДУЮЩЕЙ
        строке. Проверяются обе строки пары (параметр — в первой,
        объект — в любой, единица — в любой), без процедурных и
        пороговых маркеров.
        """
        lines = [raw.strip().lower() for raw in text.splitlines()]
        for index, line in enumerate(lines):
            if not line or len(line) > TABULAR_LINE_MAX:
                continue
            if not param_word_re.search(line):
                continue
            pair = [line]
            if index + 1 < len(lines) and lines[index + 1]:
                pair.append(lines[index + 1])
            if any(len(part) > TABULAR_LINE_MAX for part in pair):
                continue
            joined = " ".join(pair)
            if not primary_stem or primary_stem not in joined:
                continue
            if (_PROC_WINDOW_RE.search(joined)
                    or _THRESHOLD_RE.search(joined)):
                continue
            if unit_re.search(joined):
                return True
        return False

    #: Главный объектный стем вопроса (первый): обязателен в окне/строке.
    #: ANY-семантика по всем объектам признавала значением окно
    #: процедуры проверки прибора с «двигателем» без «масла» (живой
    #: случай e35 — л.232 кн.4 «увеличивайте давление в приемниках…»).
    primary_stem = object_stems[0] if object_stems else ""

    def _has_value(fragment: Fragment) -> bool:
        """Лидер с числом с единицей у параметра (без конструкции).

        Только для ЛИДЕРА (решение владельца Ф1.29: лидер со значением
        не трогается), перебор по этому уровню не ведётся — иначе
        процедуры («увеличивайте давление…») и пороги сигнализации
        вытесняют эталонных лидеров. Латин-фикс единиц — см. выше.
        """
        try:
            text = store.page_text(fragment.document, fragment.page)
        except (sqlite3.Error, TypeError, ValueError, AttributeError):
            return False
        if not text:
            return False
        text_norm = normalize_for_search(clean_search_text(text))
        if substitute_stems and not any(stem in text_norm
                                        for stem in substitute_stems):
            return False
        #: К-34: подпись «… работы … на режиме» на листе — описание
        #: процедуры/режима (л.75 «Параметры работы редуктора на режиме
        #: малого газа: — давление масла не ниже 0,5 кгс/см²»), а не
        #: таблица эксплуатационных ограничений. Смотрим по листу, а не
        #: по окну: подпись стоит выше вхождения параметра и в окно −40
        #: символов не попадает.
        if _WORK_NOTE_RE.search(text_norm):
            return False
        for match in re.finditer(re.escape(anchor), text_norm):
            start = max(0, match.start() - WINDOW_BACK)
            end = match.end() + WINDOW_FORWARD
            window_ext = text_norm[start:end + WINDOW_OBJECT_EXT]
            if not primary_stem or primary_stem not in window_ext:
                continue
            window = text_norm[start:end]
            #: К-34: окно с процедурным маркером или подписью «параметры
            #: работы …» лидером-значением не считается — иначе лист с
            #: настоящей табличной нормой не поднимается на первое место.
            if (_PROC_WINDOW_RE.search(window)
                    or _PROC_NOTE_RE.search(window)
                    or _WORK_NOTE_RE.search(window)):
                continue
            if unit_re.search(window):
                return True
        return False

    def _leader_note(fragment: Fragment) -> bool:
        """К-34: на лидере подпись процедуры/режима («Параметры работы …»)."""
        try:
            text = store.page_text(fragment.document, fragment.page)
        except (sqlite3.Error, TypeError, ValueError, AttributeError):
            return False
        if not text:
            return False
        text_norm = normalize_for_search(clean_search_text(text))
        return bool(_WORK_NOTE_RE.search(text_norm))

    def _windows(fragment: Fragment) -> tuple[bool, bool]:
        """(полное окно нормы, табличная норма) на листе фрагмента.

        К-37: третья форма нормы — строка «глагол нормирования + значение»
        (л.522 «затяните их моментом затяжки (12...14 Н•м)»); она
        возвращается как «полное окно», потому что проверка не слабее:
        слово параметра, глагол и значение стоят в одном предложении.
        """
        try:
            text = store.page_text(fragment.document, fragment.page)
        except (sqlite3.Error, TypeError, ValueError, AttributeError):
            return False, False
        if not text:
            return False, False
        text_norm = normalize_for_search(clean_search_text(text))
        if _line_norm(text):
            return True, True
        if substitute_stems and not any(stem in text_norm
                                        for stem in substitute_stems):
            return False, False
        #: К-34: подпись «… работы … на режиме» на листе — описание
        #: процедуры/режима (л.75 «Параметры работы редуктора на режиме
        #: малого газа: — давление масла не ниже 0,5 кгс/см²»), а не
        #: таблица эксплуатационных ограничений. Смотрим по листу, а не
        #: по окну: подпись стоит выше вхождения параметра и в окно −40
        #: символов не попадает.
        if _WORK_NOTE_RE.search(text_norm):
            return False, False
        if _valid_windows(text_norm, anchor,
                          [primary_stem] if primary_stem else object_stems,
                          parameter_stem) > 0:
            return True, True
        return _header_norm(text), _tabular_norm(text)

    def _header_norm(text: str) -> bool:
        """К-34: на листе есть шапка таблицы с числами ниже — норма."""
        return _header_index_for(text, anchor, object_stems) >= 0

    def _line_norm(text: str) -> bool:
        """К-37: на листе есть строка «глагол нормирования + значение».

        Случай л.522: «затяните их моментом затяжки (12...14 Н•м)» — число с
        единицей в тексте одной строкой, но ни окно нормы (нет «±»/«не
        менее»), ни табличная норма (нет слова параметра в строке) его не
        видят. Предложения берутся по дословному тексту листа: строка
        таблицы может быть разорвана переносом, а значение может стоять
        далеко от глагола. Значение и глагол должны попасть в одно
        предложение — иначе глагол одной процедуры засчитал бы число
        следующей.
        """
        return any(k37_norm_line(sentence, anchor_parameter)
                   for sentence in _k37_sentences(text))

    def _header_hint_for(text: str) -> str:
        """К-34: дословная строка шапки таблицы нормы по тексту листа.

        Строка-ссылка на место нормы: она нужна там, где значение на
        листе записано подписью («Давление масла в редукторе, кгс/см²:»),
        а видимая цитата начинается с процедуры. Пустая строка — шапки нет.
        """
        index = _header_index_for(text, anchor, object_stems)
        if index < 0:
            return ""
        raw_lines = text.splitlines()
        if index < len(raw_lines):
            return raw_lines[index].strip()
        return text_lines(text)[index].strip()

    def _first_with(index: int, position: int) -> int | None:
        """Позиция первого фрагмента с ``windows[position]`` истинным."""
        for offset, fragment in enumerate(fragments[index:10], start=index):
            full, tabular = _windows(fragment)
            if (full, tabular)[position]:
                return offset
        return None

    # Лидер: полное окно, табличная норма или значение у параметра →
    # "full" без перестановки (лидер со значением не трогается).
    # К-34: у лидера число из процедуры («Параметры работы … на режиме
    # малого газа» — л.75) лидером со значением не считается: тогда
    # норма ищется ниже в топ-10 и поднимается на первое место.
    leader_full, leader_tabular = _windows(fragments[0])
    leader_value = _has_value(fragments[0]) and not _leader_note(fragments[0])
    if leader_full or leader_tabular or leader_value:
        return fragments, "full", ""
    # Перестановка: сначала полный лист нормы, затем табличная норма.
    candidate = _first_with(1, 0)
    if candidate is None:
        candidate = _first_with(1, 1)
    if candidate is not None:
        picked = fragments[candidate]
        reordered = ([picked]
                     + [f for f in fragments if f is not picked])
        return reordered, "full", ""
    return fragments, "mention", _mention_note(question, parameter)


# --- К-20: агрегат в порядке выдачи -------------------------------------------

#: Книга-агрегат, чьи листы предпочитаются, когда вопрос про двигатель
#: (признак книги — ``documents.aggregate``, карточка К-19).
_ENGINE_AGGREGATES = frozenset({"ТВ3-117"})

#: «Двигатель» в вопросе — ТВ3-117; «ВСУ» и её обозначения — АИ-9В и SAFIR.
#: Правило работает только в сторону двигателя: в golden есть запись p19,
#: где вопрос про ВСУ SAFIR, а параметр напечатан в РЭ двигателя (п. 2.3.24).
_ENGINE_WORDS = re.compile(r"двигател", re.IGNORECASE)
_APU_WORDS = re.compile(r"\bвсу\b|вспомогательн|аи-?9|safir|сафир", re.IGNORECASE)


def names_engine(question: str) -> bool:
    """Вопрос про двигатель и не про ВСУ; иначе правило не включается."""
    engine = bool(_ENGINE_WORDS.search(question))
    apu = bool(_APU_WORDS.search(question))
    return engine and not apu


def named_aggregates(question: str) -> frozenset[str]:
    """Книги, чьи листы предпочитаются: только ТВ3-117 и только по слову."""
    return _ENGINE_AGGREGATES if names_engine(question) else frozenset()


def _aggregate_by_document(store: Store) -> dict[str, str]:
    """Признак агрегата по книгам; пусто, если колонки нет (база до v9)."""
    try:
        rows = store._connection.execute(
            "SELECT document, aggregate FROM documents").fetchall()
    except (sqlite3.OperationalError, TypeError, AttributeError) as error:
        logger.warning("documents.aggregate unavailable: %s", error)
        return {}
    return {row[0]: (row[1] or "") for row in rows}


def _split_by_aggregate(store: Store, question: str,
                        fragments: list[Fragment]
                        ) -> tuple[list[Fragment], list[Fragment]]:
    """(листы названного агрегата и книги без признака, листы чужого).

    Пустые группы — правило не включается: агрегат в вопросе не назван
    или названы оба.
    """
    named = named_aggregates(question)
    if not named or not fragments:
        return list(fragments), []
    aggregates = _aggregate_by_document(store)
    own: list[Fragment] = []
    foreign: list[Fragment] = []
    for fragment in fragments:
        aggregate = aggregates.get(fragment.document, "")
        if aggregate and aggregate not in named:
            foreign.append(fragment)
        else:
            own.append(fragment)
    return own, foreign


def prefer_aggregate_order(store: Store, question: str,
                           fragments: list[Fragment]) -> list[Fragment]:
    """Опустить листы книг чужого агрегата ниже листов двигателя.

    Правило включается только по слову «двигатель» (без слов «ВСУ»,
    «вспомогательная», «АИ-9», «Safir»): тогда листы книг АИ-9В и SAFIR
    уходят в конец выдачи. Книги без признака (РТЭ вертолёта, редуктор,
    регламенты, каталоги) равноправны и не двигаются: решение владельца
    20.11.2026 — «ответ может быть и в РТЭ, главное про двигатель ТВ3-117».

    Ничего не выбрасывается: состав выдачи и порядок внутри групп прежние,
    ``snippet`` и ``score`` не меняются, поэтому цитаты и
    :func:`pdfgraph.verify.verify_citations` не затрагиваются.
    """
    own, foreign = _split_by_aggregate(store, question, fragments)
    return own + foreign


#: Сколько верхних фрагментов просматривает правило формулы назначения (К-41).
PURPOSE_ORDER_SCAN = 5
#: Выключатель правила К-41 (замер «до/после»): ``0`` — порядок прежний.
PURPOSE_ORDER_ENV = "PDFGRAPH_PURPOSE_ORDER"


def purpose_order_enabled() -> bool:
    """Правило К-41 включено? ``PDFGRAPH_PURPOSE_ORDER=0`` — выключено.

    По умолчанию включено. Переменная читается при каждом вызове, как
    у остальных выключателей поиска: правка видна без перезапуска и не
    требует правки кода для замера «до».
    """
    return os.environ.get(PURPOSE_ORDER_ENV, "1").strip() != "0"


#: Служебные слова вопроса для поиска объекта («для чего нужен …»).
_PURPOSE_QUESTION_STOP = frozenset((
    "для", "чего", "зачем", "что", "делает", "делают", "такое", "как",
    "устроен", "устроена", "устроено", "нужен", "нужна", "нужны", "нужно",
    "назначение", "это", "чем", "отличается", "каким", "образом", "был",
    "была", "было", "быть", "есть", "сер", "предназначен", "предназначена",
    "служит", "служат", "используется", "применяется", "является",
    "работает", "служба", "работа", "применение",
))


def _purpose_object_terms(question: str) -> list[str]:
    """Основы объекта вопроса для К-41 (без обозначений).

    Обозначения проверяются отдельно признанием гейтов (З↔3, латиница),
    поэтому сюда не входят; слова сводятся к первой половине (не меньше
    4 знаков) — так «соединительный хомут» и «хомут» находятся одинаково.
    """
    from pdfgraph.norms import _stem

    terms: list[str] = []
    for token in normalize_for_search(question).split():
        if token in _PURPOSE_QUESTION_STOP or len(token) < 4:
            continue
        if token.isdigit() or "-" in token:
            continue
        stem = _stem(token)
        if stem not in terms:
            terms.append(stem[:max(4, len(stem) // 2)])
    return terms


def _purpose_promoted(store: Store, question: str,
                      fragments: list[Fragment],
                      texts: list[str], terms: list[str],
                      designators: list[str]) -> list[int]:
    """Индексы листов назначения (первой группой) среди ``texts``.

    Первый проход (строгое условие владельца) — на листе стоит обозначение
    вопроса и формула назначения. Второй (мягкая сторона) — формула рядом
    с объектом на листе; он нужен, когда обозначения на листах выдачи нет
    вовсе (вопрос без обозначения — «соединительный хомут»): иначе правило
    молчит, и каталог-лист без описания остаётся лидером.
    """
    from pdfgraph.gates import _designator_in_text
    from pdfgraph.humanize import explain_display_items

    def _formula(fragment: Fragment) -> bool:
        try:
            items, purpose_found = explain_display_items(
                store, question, fragment.document, fragment.page)
        except (sqlite3.Error, TypeError, ValueError) as error:
            # Текст листа недоступен — правило молчит, порядок прежний.
            logger.warning("purpose order skipped (%s p.%s): %s",
                           getattr(fragment, "document", ""),
                           getattr(fragment, "page", ""), error)
            return False
        return bool(purpose_found and items)

    by_designator = [
        index for index, text in enumerate(texts)
        if any(_designator_in_text(text, designator)
               for designator in designators[:1])
        and _formula(fragments[index])]
    if by_designator:
        return by_designator
    return [index for index, text in enumerate(texts)
            if any(term in normalize_for_search(text) for term in terms)
            and _formula(fragments[index])]


def prefer_purpose_order(store: Store, question: str,
                         fragments: list[Fragment]) -> list[Fragment]:
    """К-41: лист с формулой назначения — выше листов без неё.

    Решение владельца 25.11.2026: правило решает по ТЕКСТУ листа, а не по
    ``page_kind``. На вопросе с интентом «назначение» лист, где рядом с
    объектом вопроса стоит формула назначения («предназначен для»,
    «служит для», «используется для»; тиры глаголов Г2в), поднимается
    над листами без такой формулы — в том числе над ``table``. Формула
    и объект проверяются готовым отбором показа Г2
    (:func:`pdfgraph.humanize.explain_display_items`): объект вопроса в
    якоре или рядом с ним, перечисление состава исключено (Г2в п.4).

    Ничего не выбрасывается: состав выдачи, ``snippet`` и ``score``
    прежние, поэтому цитаты и :func:`pdfgraph.verify.verify_citations`
    не затрагиваются. Формулы нет ни у одного листа топ-5 — порядок
    прежний (байт-в-байт); формула уже у лидера — тоже прежний.
    """
    if not fragments or question_intent(question) != "назначение":
        return list(fragments)
    from pdfgraph.gates import question_designators

    top = fragments[:PURPOSE_ORDER_SCAN]
    texts = [store.page_text(str(fragment.document), int(fragment.page)) or ""
             for fragment in top]
    found = _purpose_promoted(store, question, top, texts,
                              _purpose_object_terms(question),
                              question_designators(question))
    if found and found != list(range(len(found))):
        promoted = {id(top[index]) for index in found}
        first = [fragment for fragment in fragments if id(fragment) in promoted]
        rest = [fragment for fragment in fragments
                if id(fragment) not in promoted]
        return first + rest
    if found:
        # Формула уже у лидера — порядок прежний.
        return list(fragments)
    # К-46: обозначение есть, а формулы нет в топ-5 — лист назначения
    # ищется по корпусу: он может вообще не входить в выдачу (К-62:
    # РТЭ кн. 7 л. 16 для ИН-4 — лексика ранг 14, вектор глубже топ-50).
    designators = question_designators(question)
    if designators:
        leader_score = fragments[0].score if fragments else 0.0
        sheet = purpose_sheet_by_designator(store, question, designators[0],
                                            leader_score)
        if sheet is not None:
            for position, fragment in enumerate(fragments):
                if str(fragment.document) == str(sheet.document) \
                        and int(fragment.page) == int(sheet.page):
                    return [fragment] + [other for index, other
                                         in enumerate(fragments)
                                         if index != position]
            return [sheet] + list(fragments)
    return list(fragments)


#: К-46: формула назначения/состава рядом с обозначением объекта.
#: «Контактор предназначен…» на соседней строке — формула чужого
#: предмета; предмет вопроса — тот, у чьего обозначения стоит формула
#: в окне. Состав («в комплект … входят … ИН-4») тоже формула (К-62).
_PURPOSE_FORMULA_WINDOW_RE = re.compile(
    r"предназнач\w*|служит\s+для|используется\s+для|применяется\s+для"
    r"|в\s+комплект\w*|в\s+состав\w*|входит|входят")
#: Окно вокруг обозначения для проверки формулы (знаков).
PURPOSE_FORMULA_WINDOW = 150
#: Границы сниппета нового лидера от вхождения обозначения (знаки).
PURPOSE_SNIPPET_BACK = 160
PURPOSE_SNIPPET_FORWARD = 240
#: Сколько кандидатов из FTS проверяется точной сверкой и формулой.
PURPOSE_CORPUS_LIMIT = 200


def _purpose_designator_patterns(designator: str) -> list[str]:
    """Нормализованные формы обозначения для LIKE по pages_fts (К-46).

    Учитывает запись без дефиса/с пробелом и пару З↔3 (К-37).
    """
    from pdfgraph.gates import _has_digit

    norm = normalize_for_search(designator)
    forms = [norm, norm.replace("-", " "), re.sub(r"[-./\s]", "", norm)]
    if _has_digit(designator):
        if "з" in norm:
            forms.append(norm.replace("з", "3"))
        elif "3" in norm:
            forms.append(norm.replace("3", "з"))
    patterns: list[str] = []
    for form in forms:
        like = f"%{form}%"
        if form and like not in patterns:
            patterns.append(like)
    return patterns


def _purpose_window_formula(text_norm: str, designator: str) -> bool:
    """Формула назначения стоит рядом с обозначением объекта (К-46)."""
    variants = [pattern[1:-1]
                for pattern in _purpose_designator_patterns(designator)]
    for variant in variants:
        start = 0
        while True:
            pos = text_norm.find(variant, start)
            if pos < 0:
                break
            window = text_norm[max(0, pos - PURPOSE_FORMULA_WINDOW):
                               pos + len(variant) + PURPOSE_FORMULA_WINDOW]
            if _PURPOSE_FORMULA_WINDOW_RE.search(window):
                return True
            start = pos + 1
    return False


def _purpose_kind_rank(kind: str) -> int:
    """Порядок выбора корпусного листа назначения (К-46)."""
    return {"purpose": 0, "scheme": 1, "other": 2,
            "techcard": 3}.get(kind, 4)


def purpose_sheet_by_designator(store: Store, question: str,
                                designator: str,
                                leader_score: float) -> Fragment | None:
    """К-46: лист назначения объекта по корпусу, а не только по выдаче.

    Лист с формулой объекта может вообще не входить в выдачу (К-62:
    РТЭ кн. 7 л. 16 для ИН-4). Кандидаты — листы FTS с обозначением;
    точность — ``_designator_in_text`` (З↔3, латиница) и формула
    назначения в окне рядом с обозначением. Порядок выбора: purpose →
    scheme → other → techcard; листы catalog/title/contents лидером не
    становятся (Д1б). ``snippet`` — дословный срез ``pages.text`` вокруг
    вхождения обозначения, поэтому проверка цитат не затрагивается.
    """
    patterns = _purpose_designator_patterns(designator)
    if not patterns:
        return None
    sql = ("SELECT pg.document, pg.page, pg.system_code, "
           "pg.subsystem_code, pg.text, pg.page_kind "
           "FROM pages_fts AS fts JOIN pages AS pg "
           "ON pg.document = fts.document "
           "AND pg.page = CAST(fts.page AS INTEGER) WHERE ("
           + " OR ".join("fts.body LIKE ?" for _ in patterns)
           + ") ORDER BY pg.document, pg.page")
    try:
        rows = store._connection.execute(sql, patterns).fetchall()
    except sqlite3.Error as error:
        logger.warning("К-46: поиск листа назначения недоступен: %s",
                       error)
        return None
    from pdfgraph.gates import _designator_in_text

    candidates: list[tuple] = []
    for row in rows[:PURPOSE_CORPUS_LIMIT]:
        document, page, system_code, subsystem_code, text, kind = row
        if not text or kind in PAGE_KIND_FORBIDDEN_LEADER:
            continue
        if not _designator_in_text(text, designator):
            continue
        if not _purpose_window_formula(normalize_for_search(text),
                                       designator):
            continue
        candidates.append((document, page, system_code, subsystem_code,
                           text, kind))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (_purpose_kind_rank(item[5]),
                                      str(item[0]), int(item[1])))
    document, page, system_code, subsystem_code, text, _kind = candidates[0]
    lowered = text.lower()
    pos = -1
    for variant in (normalize_for_search(designator), designator.lower()):
        pos = lowered.find(variant)
        if pos >= 0:
            break
    if pos < 0:
        pos = 0
    start = max(0, pos - PURPOSE_SNIPPET_BACK)
    end = min(len(text), pos + PURPOSE_SNIPPET_FORWARD)
    return Fragment(document=document, page=int(page),
                    system_code=system_code or "",
                    subsystem_code=subsystem_code or "",
                    snippet=text[start:end], char_start=start,
                    char_end=end, score=leader_score, kind="text")


def without_foreign_aggregate(store: Store, question: str,
                              fragments: list[Fragment]) -> list[Fragment]:
    """Убрать из ответа листы чужого агрегата, если есть чем ответить.

    Дословные цитаты из книги ВСУ на вопрос про двигатель — не ответ, а
    соседняя техника; после отсечения цитируются только листы названного
    агрегата и книги без признака. Если своего не осталось, возвращается
    исходная выдача: правило меняет приоритет, но не лишает ответа.
    """
    own, foreign = _split_by_aggregate(store, question, fragments)
    if not foreign or not own:
        return list(fragments)
    return own


# --- К-21: выбор книги двигателя до ответа ----------------------------------

#: Текст шага выбора книги (решение владельца 20.11.2026).
ENGINE_CHOICE_QUESTION = "Уточните двигатель: {books}"
#: Порядок книг в шаге выбора; берутся только присутствующие в базе.
ENGINE_CHOICE_BOOKS = ("ТВ3-117", "АИ-9В", "SAFIR")
#: Сколько верхних фрагментов просматривает подъём техкарты (К-21, А).
ENGINE_CHOICE_SCAN = 10
#: Сколько общих основ вопроса и названия работы достаточно для подъёма.
WORK_TITLE_MIN_SHARED = 2
#: Имя двигателя в вопросе отменяет шаг выбора книги.
_ENGINE_NAME_WORDS = re.compile(r"тв3|тв-3|аи-?9|safir|сафир", re.IGNORECASE)
#: Поле техкарты с названием работы — признак листа-процедуры.
_WORK_TITLE_MARKER = "наименование работы"
#: Слова вопроса, которые не считаются основой названия работы.
_STEM_STOP = frozenset({"какой", "какая", "какое", "какие", "каков",
                        "должен", "должна", "должно", "можно", "нужно",
                        "надо", "этого", "этой", "этом", "чтобы"})


def engine_books(store: Store) -> list[str]:
    """Книги-кандидаты шага выбора: только те, что есть в базе.

    Признак агрегата читается из ``documents.aggregate`` (К-19). База без
    колонки или без книг даёт пустой список — шаг выбора не включается.
    """
    aggregates = _aggregate_by_document(store)
    present = {value for value in aggregates.values() if value}
    return [book for book in ENGINE_CHOICE_BOOKS if book in present]


def engine_choice(store: Store, question: str) -> dict | None:
    """К-21: шаг выбора книги для вопроса-процедуры про двигатель.

    Условия (решение владельца 20.11.2026): интент вопроса — процедура,
    в вопросе есть слово «двигатель» и нет имени двигателя (ТВ3-117, ТВ3,
    АИ-9, Safir), в базе не меньше двух книг-кандидатов. Гейты конкретики
    падать не обязаны: шаг стоит до их вердикта.

    Возвращает поля исхода (``decision``/``question``/``options``) или
    ``None`` — тогда путь ответа прежний. Цитат, листов и ``score`` шаг
    не содержит.
    """
    if question_intent(question) != "процедура":
        return None
    if not _ENGINE_WORDS.search(question):
        return None
    if _ENGINE_NAME_WORDS.search(question):
        return None
    books = engine_books(store)
    if len(books) < 2:
        return None
    options = [
        {
            "id": str(position),
            "label": book,
            "engine": book,
            "fragment_ids": [],
            "query_terms": [book],
        }
        for position, book in enumerate(books, start=1)
    ]
    return {
        "decision": "ask_engine",
        "question": ENGINE_CHOICE_QUESTION.format(books=" / ".join(books)),
        "reason": "книга двигателя не названа",
        "options": options,
    }


def filter_by_engine(store: Store, engine: str,
                     fragments: list[Fragment]) -> list[Fragment]:
    """Оставить листы выбранной книги и книги без признака агрегата.

    Книги без признака (РТЭ вертолёта, дополнения, регламенты, каталоги)
    остаются: они не про чужой двигатель. Порядок и ``score`` прежние.
    """
    aggregates = _aggregate_by_document(store)
    return [fragment for fragment in fragments
            if (aggregates.get(fragment.document) or "") in ("", engine)]


def engine_query_text(question: str, engine: str | None) -> str:
    """К-21: текст поискового запроса с именем выбранной книги.

    Решение владельца 20.11.2026: программа «собирает вопрос до кучи» —
    после шага выбора книги вопрос «как проверить давление масла в
    двигателе?» ищется как «как проверить давление масла в двигателе
    SAFIR?». Имя ставится перед конечным «?»; уже названная в вопросе
    книга второй раз не добавляется. Это только запрос поиска: вопрос
    ответа, цитаты и :func:`pdfgraph.verify.verify_citations` не меняются.
    """
    if not engine:
        return question
    text = " ".join((question or "").split())
    if not text:
        return engine
    if named_engine(text) == engine:
        return text
    if text.endswith("?"):
        return f"{text[:-1].rstrip()} {engine}?"
    return f"{text} {engine}"


def order_by_engine(store: Store, engine: str,
                    fragments: list[Fragment]) -> list[Fragment]:
    """К-21: листы выбранной книги — первыми, порядок внутри прежний.

    Состав выдачи не меняется: книги без признака агрегата (РТЭ, РО,
    каталоги) остаются подтверждением — информация про двигатель бывает
    и там, — но первая цитата берётся из книги, которую выбрал инженер.
    ``score`` и ``snippet`` не затрагиваются, поэтому цитаты и
    :func:`pdfgraph.verify.verify_citations` работают как раньше.
    """
    aggregates = _aggregate_by_document(store)
    own = [fragment for fragment in fragments
           if (aggregates.get(fragment.document) or "") == engine]
    rest = [fragment for fragment in fragments
            if (aggregates.get(fragment.document) or "") != engine]
    return own + rest


def _question_stems(question: str) -> list[str]:
    """Основы слов вопроса для сверки с названием работы (первые 6 букв)."""
    words = re.findall(r"[а-яёa-z0-9\-]{4,}",
                       (question or "").lower().replace("ё", "е"))
    return sorted({word[:6] for word in words if word not in _STEM_STOP})


def named_engine(question: str) -> str | None:
    """Книга двигателя, названная в вопросе словами; ``None`` — не названа.

    После шага выбора книги (К-21) имя двигателя уже стоит в запросе —
    по нему и фильтруется выдача этой же функцией.
    """
    lowered = (question or "").lower().replace("ё", "е")
    if re.search(r"тв3|тв-3", lowered):
        return "ТВ3-117"
    if re.search(r"аи-?9", lowered):
        return "АИ-9В"
    if re.search(r"safir|сафир", lowered):
        return "SAFIR"
    return None


def prefer_work_title(store: Store, question: str,
                      fragments: list[Fragment]) -> list[Fragment]:
    """Поднять лист-техкарту с совпадением названия работы (К-21, А).

    Среди верхних :data:`ENGINE_CHOICE_SCAN` фрагментов ищется лист типа
    ``techcard`` с полем «Наименование работы», у которого больше всего
    общих с вопросом основ; при не меньше :data:`WORK_TITLE_MIN_SHARED`
    общих основ лист становится первым. Меняется только порядок: состав
    выдачи, ``snippet`` и ``score`` не затрагиваются, поэтому цитаты и
    :func:`pdfgraph.verify.verify_citations` работают как раньше.
    """
    listed = list(fragments)
    scan = listed[:ENGINE_CHOICE_SCAN]
    stems = _question_stems(question)
    if len(scan) < 2 or not stems:
        return listed
    best_index = -1
    best_shared = 0
    for index, fragment in enumerate(scan):
        try:
            kind = store.page_kind(fragment.document, fragment.page)
            text = store.page_text(fragment.document, fragment.page) or ""
        except (sqlite3.Error, TypeError, ValueError, AttributeError) as error:
            logger.warning("work title: лист %s:%s недоступен: %s",
                           getattr(fragment, "document", ""),
                           getattr(fragment, "page", ""), error)
            continue
        if kind != "techcard":
            continue
        lowered = text.lower().replace("ё", "е")
        if _WORK_TITLE_MARKER not in lowered:
            continue
        shared = sum(1 for stem in stems if stem in lowered)
        if shared > best_shared:
            best_index, best_shared = index, shared
    if best_index < 0 or best_shared < WORK_TITLE_MIN_SHARED:
        return listed
    promoted = listed[:]
    promoted.insert(0, promoted.pop(best_index))
    return promoted


def _build_answer_core(
    store: Store,
    question: str,
    aircraft_type: str | None = None,
    answerer: Answerer | None = None,
    min_score: float = 0.35,
    use_rag_fusion: bool = False,
    use_synthesis: bool = False,
    llm_settings=None,
    search_mode: str | None = None,
    engine: str | None = None,
) -> Answer:
    """Retrieve evidence and construct an answer, refusing unsupported queries.

    Call :func:`pdfgraph.verify.verify_citations` before showing any returned
    answer, regardless of which ``answerer`` implementation produced it.

    With ``use_rag_fusion`` the retrieval goes through
    :func:`pdfgraph.rag_fusion.rag_search` (LLM query expansion + RRF); the
    module is imported lazily so the default path stays free of it. Without
    it, ordinary :func:`pdfgraph.query.search` is used. With a configured
    ``llm_settings`` and ``use_synthesis``, the answer is synthesized from the
    retrieved fragments and each citation's exact snippet is verified. The
    ``min_score`` threshold and existing positional arguments are unchanged.

    ``engine`` (К-21) — книга двигателя, выбранная на шаге ``ask_engine``:
    её имя подставляется в текст поискового запроса (:func:`engine_query_text`),
    поиск, порядок К-20 и гейты работают по составному тексту, выдача
    сужается до её листов и книг без признака агрегата, её листы идут
    первыми (:func:`order_by_engine`), а лист-техкарта с совпадением
    названия работы поднимается в лидеры. Вопрос ответа, ``snippet`` и
    проверка цитат остаются на исходном тексте. Без ``engine`` и без имени
    двигателя в вопросе вопрос-процедура получает исход ``ask_engine``
    (поле ``engine_choice``) вместо ответа.

    ``search_mode`` переопределяет режим гибридного поиска из
    ``PDFGRAPH_SEARCH_MODE`` (:func:`pdfgraph.query.effective_search_mode`):
    в гибридных режимах лексическая выдача и семантические листы
    (:func:`pdfgraph.query.vector_search`) сливаются по рангам через
    :func:`pdfgraph.rag_fusion.fuse_hybrid` (RRF; k и буст точных веток —
    из конфига), и только после слияния отсекается топ-10; пустая
    лексика в режиме по умолчанию по-прежнему даёт отказ без вызова
    модели. Лист,
    помеченный «Продолжение табл.», расширяется предыдущим листом как
    дословным фрагментом ``kind="continuation"`` (источник цитирует
    «листы N–N+1», когда подтверждены оба листа).
    """
    # К-21 (решение владельца 20.11.2026): книга, выбранная на шаге
    # ask_engine, подставляется в текст поискового запроса — поиск идёт
    # «по вопросу с книгой», как если бы инженер набрал её сам. Вопрос
    # ответа, гейты, цитаты и verify остаются на исходном тексте.
    search_question = engine_query_text(question, engine)
    if search_question != question:
        logger.debug("engine=%s -> поисковый запрос %r", engine,
                     search_question)
    if use_rag_fusion:
        from pdfgraph.rag_fusion import rag_search
        fragments = rag_search(store, search_question, aircraft_type, limit=10,
                               settings=llm_settings, search_mode=search_mode)
    else:
        # Лексический поиск остаётся патчабельным входом существующих
        # тестов (они подменяют answer_module.search); векторный канал
        # подключается по режиму ВТОРЫМ каналом слияния (Ф1.1): RRF до
        # отсечения, k и буст точных веток — из конфига rag_fusion,
        # топ-10 ответа формируется только после слияния.
        from pdfgraph.rag_fusion import (FUSION_CHANNEL_DEPTH, fuse_hybrid,
                                         make_specificity_fn)
        from pdfgraph.rerank import effective_rerank_enabled

        channel_depth = max(10, FUSION_CHANNEL_DEPTH)
        # Ф1.16: при включённом переранжировщике лексика отдаёт в пул
        # топ-50 (широкий пул карточки); с выключенным — прежние топ-10,
        # порядок байт-в-байт прежний.
        rerank_on = effective_rerank_enabled()
        fragments = search(store, search_question, aircraft_type,
                           channel_depth)[
            :channel_depth if rerank_on else 10]
        mode_now = (effective_search_mode()
                    if search_mode is None else search_mode)
        # Ф1.9/Ф1.9б: точный номер карты (с суффиксами или без) — без
        # слияния с семантикой (та же причина, что в query.hybrid_search:
        # шум и зависимость специфичности от написания номера).
        if techcard_query(question):
            pass
        elif mode_now != "lexical" and (mode_now == "hybrid_full" or fragments):
            vector_ranking = vector_search(store, search_question,
                                           limit=channel_depth,
                                           aircraft_type=aircraft_type)
            fragments = fuse_hybrid(fragments, vector_ranking,
                                    limit=10,
                                    spec_fn=make_specificity_fn(
                                        store, search_question),
                                    store=store, question=search_question,
                                    aircraft_type=aircraft_type)
    # Лист-продолжение таблицы расширяется предыдущим листом: дословный
    # кусок с kind="continuation" (Ф1.0). Вызывается после любой ветки
    # поиска — к отказу (пустой список) ничего не добавляет.
    fragments = expand_continuations(store, fragments)
    # К-20: листы книг чужого агрегата — ниже листов названного в вопросе.
    # Гейты ниже смотрят уже на этот порядок; состав выдачи не меняется.
    # К-21: агрегат берётся из составного запроса — иначе слово «двигатель»
    # в исходном вопросе читается как ТВ3-117 и выбор ВСУ не действует.
    fragments = prefer_aggregate_order(store, search_question, fragments)
    # К-41 (решение владельца 25.11.2026): на вопросе «назначение» лист с
    # формулой назначения рядом с объектом вопроса — выше листов без неё
    # (в том числе выше таблиц каталога). Состав выдачи и score прежние.
    if purpose_order_enabled():
        fragments = prefer_purpose_order(store, search_question, fragments)
    # К74 (замер этапа 1): лидер-обрывок — короткий лист, почти весь из
    # обрывков OCR (л.39 Каталога кн.1: 170 знаков, frag 0.50) — уступает
    # первое место следующему содержательному листу. Состав выдачи, score
    # и поиск прежние; лист остаётся в списке листов и в соседях. Правило
    # стоит до гейтов и до синтеза: гейты и модель видят уже нового лидера.
    fragments = demote_shredded_leader(store, fragments)
    mode = "rag-fusion" if use_rag_fusion else "обычный поиск"
    synthesis_enabled = bool(
        use_synthesis and llm_settings is not None
        and getattr(llm_settings, "api_key", "").strip()
    )
    if synthesis_enabled:
        mode += "+aitunnel"
    best_score = max((fragment.score for fragment in fragments), default=0.0)
    logger.debug("question=%r mode=%s -> %d fragments, best_score=%.4f "
                 "(min_score=%.3f)", question, mode, len(fragments),
                 best_score, min_score)
    # К-21: вопрос-процедура про двигатель без имени книги — отдельный исход
    # «выбор книги» до вердикта гейтов. Цитат на этом шаге нет; выбранная
    # книга приходит параметром ``engine`` со следующего запроса.
    if engine is None and named_engine(question) is None:
        choice = engine_choice(store, question)
        if choice is not None:
            logger.debug("question=%r -> ask_engine (%s)", question,
                         choice["question"])
            return Answer(
                question=question,
                claims=[],
                fragments=[],
                reason=choice["reason"],
                engine_choice=choice,
            )
    if not fragments:
        logger.debug("question=%r -> refusal (%s)", question,
                     "нет фрагментов")
        return Answer(
            question=question,
            claims=[],
            fragments=fragments,
            refusal=True,
            reason="нет подтверждений в документах",
        )

    # К-21: книга двигателя выбрана на прошлом шаге — выдача сужается до
    # её листов и книг без признака агрегата, а лист-техкарта с совпадением
    # названия работы идёт первой. Своего не осталось — выдача прежняя:
    # правило не лишает ответа.
    if engine is not None:
        narrowed = filter_by_engine(store, engine, fragments)
        if narrowed:
            fragments = narrowed
        fragments = prefer_work_title(store, question, fragments)

    # Ф1.3б + Ф1.4: гейты отказа по конкретике и третий исход — уточняющий
    # вопрос. Отказ остаётся для чужой техники, провала aircraft_type и
    # гейт-провала на однородной выдаче (уточнять нечем); поиск, слияние
    # и verify_citations не затрагиваются (verify вызывается дальше).
    from pdfgraph.gates import decide_outcome
    outcome = decide_outcome(store, search_question, fragments)
    if outcome.decision == "refuse":
        logger.debug("question=%r -> refusal (gates): %s", question,
                     outcome.reason)
        return Answer(
            question=question,
            claims=[],
            fragments=fragments,
            refusal=True,
            reason=outcome.reason,
        )
    if outcome.decision == "clarify":
        logger.debug("question=%r -> clarify (%s)", question, outcome.reason)
        return Answer(
            question=question,
            claims=[],
            fragments=outcome.fragments,
            reason=outcome.reason,
            clarification={
                "decision": outcome.decision,
                "question": outcome.clarify_question,
                "reason": outcome.reason,
                "options": list(outcome.options),
            },
        )

    # К-13: классификатор исхода может поднять лист пула с конкретикой
    # вопроса — порядок цитат берётся из outcome.fragments, чтобы claims
    # и verify_citations работали с тем же лидером.
    if outcome.decision == "answer" and outcome.fragments:
        fragments = list(outcome.fragments)
        # К-21: гейты могли переставить выдачу — техкарта с совпадением
        # названия работы возвращается в лидеры, claim и цитаты берут её.
        if engine is not None:
            fragments = prefer_work_title(store, question, fragments)

    if synthesis_enabled:
        from pdfgraph.rag_fusion import classify_answerability
        classification = classify_answerability(
            llm_settings, question, fragments,
        )
        decision = classification.get("decision")
        if decision == "clarify":
            return Answer(
                question=question,
                claims=[],
                fragments=fragments,
                reason=classification.get("reason", ""),
                clarification=classification,
            )
        if decision == "refuse":
            return Answer(
                question=question,
                claims=[],
                fragments=fragments,
                refusal=True,
                reason=classification.get(
                    "reason", "нет подтверждений в документах"),
            )
        if decision != "answer":
            return Answer(
                question=question,
                claims=[],
                fragments=fragments,
                refusal=True,
                reason="нет подтверждений в документах",
            )

    if best_score < min_score:
        logger.debug("question=%r -> refusal (best_score %.4f < %.3f)",
                     question, best_score, min_score)
        return Answer(
            question=question,
            claims=[],
            fragments=fragments,
            refusal=True,
            reason="нет подтверждений в документах",
        )

    # Ф1.29: лидер ответа — лист со значением, не с упоминанием.
    # ПОСЛЕ гейтов отказа/уточнения и min_score: refusal/clarify метрики
    # не меняются; best_score — max по списку, от порядка не зависит;
    # claims строятся ПОСЛЕ перестановки, Claim.evidence корректен.
    fragments, answer_state, mention_note = _value_leader_state(
        store, question, fragments)
    # К-20: перестановка «лидер со значением» не должна возвращать книгу
    # чужого агрегата наверх, и цитировать её в ответе тоже не надо:
    # листы названного агрегата и книги без признака остаются, чужие — нет.
    # К-21: агрегат берётся из составного запроса — иначе выбор книги ВСУ
    # отменяется словом «двигатель» в исходном вопросе.
    fragments = without_foreign_aggregate(store, search_question, fragments)
    # К-21: первая цитата — из книги, выбранной на шаге ask_engine; книги
    # без признака остаются ниже как подтверждение.
    if engine is not None:
        fragments = order_by_engine(store, engine, fragments)
    logger.debug("question=%r -> answer_state=%s", question, answer_state)

    if synthesis_enabled:
        from pdfgraph.rag_fusion import synthesize_answer
        synthesis = synthesize_answer(
            store, question, fragments, llm_settings,
            answerability_checked=True,
        )
        if synthesis.get("refusal"):
            return Answer(
                question=question,
                claims=[],
                fragments=fragments,
                refusal=True,
                reason=synthesis.get("reason", "LLM недоступен"),
            )

        answer_text = str(synthesis.get("answer", "")).strip()
        citations = synthesis.get("citations", [])
        by_location = {
            (fragment.document, fragment.page): index
            for index, fragment in enumerate(fragments)
        }
        claims: list[Claim] = []
        if not citations:
            claims.append(Claim(
                text="",
                evidence=[],
                answer_text=f"[НЕ ПОДТВЕРЖДЕНО] {answer_text}".strip(),
            ))
        else:
            for citation_index, citation in enumerate(citations):
                document = str(citation.get("document", ""))
                snippet = str(citation.get("snippet", ""))
                try:
                    page = int(citation.get("page"))
                except (TypeError, ValueError):
                    page = -1
                fragment_index = by_location.get((document, page), -1)
                claims.append(Claim(
                    text=snippet,
                    evidence=[fragment_index],
                    # Show the synthesis once; following rows are separate
                    # source citations for the same answer.
                    answer_text=answer_text if citation_index == 0 else "",
                ))

        synthesized = Answer(
            question=question,
            claims=claims,
            fragments=fragments,
            answer_state=answer_state,
        )
        # Ф1.29: честная фраза «mention» — строкой-статусом, не цитатой.
        if mention_note:
            synthesized.param_norm_missing = mention_note
        # Verify the source snippets before displaying the LLM prose. The GUI
        # rechecks the same evidence before rendering its verified stamp.
        from pdfgraph.verify import verify_citations
        checks = verify_citations(synthesized, store)
        for claim_index, claim in enumerate(synthesized.claims):
            claim_checks = [check for check in checks
                            if check.claim_index == claim_index]
            if not claim_checks or not all(check.ok for check in claim_checks):
                marker = "[НЕ ПОДТВЕРЖДЕНО]"
                claim.answer_text = (
                    f"{marker} {answer_text}".strip()
                    if claim.answer_text else marker
                )
        return synthesized

    selected_answerer = answerer if answerer is not None else ExtractiveAnswerer()
    answer = selected_answerer.answer(question, fragments)
    answer.answer_state = answer_state
    # Ф1.29: честная фраза «mention» — строкой-статусом, не цитатой
    # (CLI и веб печатают param_norm_missing уже существующим путём).
    if mention_note:
        answer.param_norm_missing = mention_note
    logger.debug("question=%r -> answer with %d claims",
                 question, len(answer.claims))
    return answer


def _question_norms(question: str) -> tuple[str, str, list[str]]:
    """(параметр, его стем, объектные стемы) вопроса-значения.

    Общие входные данные правил Ф1.29 и К-34: маркер значения, параметр
    из словаря норм и значимые слова вопроса (кроме параметра и служебных).
    Пустые значения — вопрос не о значении (или параметра нет в словаре).
    """
    from pdfgraph.norms import _PARAMETERS, _stem, is_value_question
    from pdfgraph.terms import effective_terms_enabled, expand_question

    expanded = ""
    if effective_terms_enabled():
        expanded = expand_question(question) or ""
    ok, parameter, objects = is_value_question(expanded or question)
    if not ok:
        return "", "", []
    parameter_stem = _PARAMETERS.get(parameter, "")
    object_stems = [
        (_stem(normalize_for_search(word))
         if not word.isdigit() and "-" not in word else word)
        for word in objects
    ]
    return parameter, parameter_stem, object_stems


def norm_header_hint(store: Store, question: str,
                     fragments: list[Fragment]) -> str:
    """К-34/К-37.1: дословная строка нормы на лидере ответа.

    Публичная обёртка над тем же расчётом, что ведёт лидера в
    :func:`_value_leader_state`: вопрос-значение с параметром из словаря
    норм и объектные стемы вопроса. Строка нормы берётся двумя правилами —
    «глагол нормирования + значение в предложении» (К-37.1,
    :func:`_norm_line_hint_for`) и шапка таблицы с числами в пределах
    :data:`TABLE_HEADER_LOOKAHEAD` строк (К-34). Возвращается только строка
    (кусок листа дословно); пустая строка — ни нормы, ни шапки, вопроса о
    значении нет или лидера нет. В claims и проверку цитат не ходит.
    """
    if not fragments:
        return ""
    parameter, parameter_stem, object_stems = _question_norms(question)
    if not parameter_stem or not object_stems:
        return ""
    leader = fragments[0]
    #: Тот же вход, что у перестановки лидера: строки листа ищут оба правила —
    #: строка нормы по предложениям, шапка по строкам (:func:`text_lines`).
    line = _norm_line_hint_for(store, leader, parameter, object_stems)
    if line:
        return line
    try:
        text = store.page_text(leader.document, leader.page)
    except (sqlite3.Error, TypeError, ValueError, AttributeError):
        return ""
    return _header_hint_for(text, parameter_stem, object_stems)


def build_answer(
    store: Store,
    question: str,
    aircraft_type: str | None = None,
    answerer: Answerer | None = None,
    min_score: float = 0.35,
    use_rag_fusion: bool = False,
    use_synthesis: bool = False,
    llm_settings=None,
    search_mode: str | None = None,
    engine: str | None = None,
) -> Answer:
    """Retrieve evidence and construct an answer, refusing unsupported queries.

    Контракт и все параметры прежние (см. :func:`_build_answer_core`).
    Ф1.7: ответ дополняется окном соседних листов ``neighbors`` к топ-5
    (отдельный список ссылок с подписью «может быть продолжение»,
    без цитат); выдача и порядок топ-5 не меняются. Флаг
    ``PDFGRAPH_NEIGHBORS=0`` отключает окно — ответ идентичен прежнему.
    Ф0.3в: применимость по борту вопроса — честный отказ «документации
    по борту N в базе нет» (п. 4) и пометка на ответе, если лидер —
    дополнение к чужим бортам (п. 3); цитаты и verify не затронуты.
    """
    answer = _build_answer_core(
        store, question, aircraft_type, answerer, min_score,
        use_rag_fusion, use_synthesis, llm_settings, search_mode, engine)
    # Д1б: интент вопроса ↔ тип листа — поверх готовой выдачи. Существующие
    # отказ и уточнение (гейты Ф1.3б/Ф1.4) не переопределяются; поиск,
    # веса и проверка цитат не затрагиваются.
    # К-21: шаг выбора книги цитат не несёт — вердикты поверх пустой
    # выдачи (тип листа, применимость, норма параметра) к нему не
    # применяются, иначе выбор книги стал бы отказом.
    if answer.engine_choice is None and not answer.refusal \
            and not answer.clarification:
        # К-21: вердикты типа листа и нормы смотрят на составной запрос —
        # при выбранной книге техкарта ищется в ней, а не в общей выдаче.
        verdict_question = engine_query_text(question, engine)
        page_outcome = page_kind_verdict(store, verdict_question,
                                         answer.fragments)
        if page_outcome.decision == "refuse":
            answer = Answer(question=question, claims=[],
                            fragments=page_outcome.fragments,
                            refusal=True, reason=page_outcome.reason)
        elif page_outcome.decision == "clarify":
            answer = Answer(question=question, claims=[],
                            fragments=page_outcome.fragments,
                            reason=page_outcome.reason,
                            clarification=page_outcome.clarification)
        elif page_outcome.decision == "promote":
            _apply_page_kind_promotion(answer, page_outcome.fragments)
        elif page_outcome.decision == "annotate":
            answer.page_kind_missing = page_outcome.reason
    reason, warning = applicability_verdict(store, question,
                                            answer.fragments)
    if reason and not answer.refusal:
        answer = Answer(question=question, claims=[],
                        fragments=answer.fragments, refusal=True,
                        reason=reason)
    # Ф2.10: вопрос о параметре — поверх готовой выдачи (п. 5 карточки:
    # поиск, гейты, verify, веса не тронуты). «Нормы не нашёл» — отказ
    # по решению владельца, как в Ф0.3в; листы выдачи сохраняются во
    # фрагментах, статус печатается CLI и вебом через поле
    # param_norm_missing. Уточнение (rc=3) не переопределяется.
    param_status = param_norm_verdict(store, question, answer.fragments)
    if param_status and not answer.refusal and not answer.clarification:
        answer = Answer(question=question, claims=[],
                        fragments=answer.fragments, refusal=True,
                        reason=param_status, param_norm_missing=param_status)
    answer.neighbors = collect_neighbors(store, answer.fragments)
    answer.applicability_warning = warning
    # Ф1.9: карты из списка суффиксов, которых нет в базе; строкой, не
    # цитатой. Заполняется и при отказе — инженеру полезно знать, какие
    # именно карты не нашлись, даже когда ответа нет.
    answer.techcard_missing = techcard_missing_suffixes(
        store, question, aircraft_type)
    answer.techcard_more = techcard_section_more(
        store, question, aircraft_type)
    # Ф2.5: карточки карт вместо человеческого абзаца; Claim.text
    # (дословный сниппет-цитата) и verify не меняются.
    answer.techcard = collect_techcards(store, question, answer.fragments)
    # К-68: номер карты живёт в нескольких книгах — варианты по строкам и
    # пометка близкого номера (строка «похожий номер, не эта карта»).
    # Строки-ссылки, не цитаты: claims и verify их не считают.
    answer.techcard_variants, answer.techcard_similar = techcard_variant_rows(
        store, question)
    # Ф2.3: человеческое начало ответа — Claim.answer_text; Claim.text
    # (дословный сниппет-цитата) и verify не меняются. Для карточных
    # ответов абзац не собирается (Ф2.5).
    if not answer.refusal and answer.claims and not answer.techcard:
        from pdfgraph.humanize import lead_paragraph

        leader = answer.fragments[0] if answer.fragments else None
        if leader is not None and answer.claims[0].answer_text is None:
            paragraph, _fallback = lead_paragraph(store, question, leader)
            answer.claims[0].answer_text = paragraph or None
    # К-34: норма записана подписью таблицы, а цитата начинается с
    # процедуры листа («После запуска прогрейте редуктор…»). Строка шапки
    # («Давление масла в редукторе, кгс/см²:») ставится первой строкой
    # ответа — дословная, из того же листа; Claims.text (цитата для
    # проверки), порядок листов и отказ не меняются.
    if not answer.refusal and answer.claims:
        hint = norm_header_hint(store, question, answer.fragments)
        if hint:
            answer.param_norm_hint = hint
            first = answer.claims[0]
            current = first.answer_text or ""
            if hint.lower() not in current.lower():
                first.answer_text = (hint + "\n" + current).strip()
    return answer
