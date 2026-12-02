"""Machine-check answer citations against the stored source sheets."""

import logging
import re
from dataclasses import dataclass

from pdfgraph.answer import Answer
from pdfgraph.store import Store
from pdfprepare.normalize import normalize_for_search

logger = logging.getLogger(__name__)


@dataclass
class CitationCheck:
    """Verification result for one claim's reference to a sheet."""

    document: str
    page: int
    claim_index: int
    ok: bool
    reason: str


def verify_citations(answer: Answer, store: Store) -> list[CitationCheck]:
    """Check every claim reference against its sheet and original page text.

    Search normalization is applied only to temporary copies used for the
    substring comparison; neither the stored page text nor claim text changes.
    """
    checks: list[CitationCheck] = []
    for claim_index, claim in enumerate(answer.claims):
        if not claim.evidence:
            checks.append(CitationCheck(
                document="", page=-1, claim_index=claim_index, ok=False,
                reason="текст не найден на листе",
            ))
            continue

        for fragment_index in claim.evidence:
            if not 0 <= fragment_index < len(answer.fragments):
                checks.append(CitationCheck(
                    document="", page=-1, claim_index=claim_index, ok=False,
                    reason="лист отсутствует в графе",
                ))
                continue

            fragment = answer.fragments[fragment_index]
            document, page = fragment.document, fragment.page
            # Лист считается существующим, если он есть в графе или в
            # таблице pages (store.page_text даёт "" и для пустой записи,
            # и для отсутствующей — оба не подтверждают дословную цитату;
            # юнит-сторы Ф1.0 строятся без узлов графа).
            if (not store.has_node("sheet", f"{document}:{page}")
                    and not store.page_text(document, page)):
                checks.append(CitationCheck(
                    document=document, page=page, claim_index=claim_index,
                    ok=False, reason="лист отсутствует в графе",
                ))
                continue

            page_text = store.page_text(document, page)
            normalized_claim = normalize_for_search(claim.text)
            normalized_page = normalize_for_search(page_text)
            found = bool(normalized_claim) and normalized_claim in normalized_page
            checks.append(CitationCheck(
                document=document,
                page=page,
                claim_index=claim_index,
                ok=found,
                reason="" if found else "текст не найден на листе",
            ))
    return checks


def all_verified(checks: list[CitationCheck]) -> bool:
    """Return True only when at least one citation exists and all are valid."""
    return bool(checks) and all(check.ok for check in checks)


# --- К-3: числовая честность показа ------------------------------------------
#
# Слой показа строится из текста листа и правил чистки: пункты и абзац
# могут содержать числа, единицы и обозначения, которые в дословной
# цитате (Claim.text) не видны. Проверка сверяет каждый такой элемент с
# дословным доказательством: Claim.text всех пунктов, display["quote"] и
# текст самого листа. Нормализуются только копии — pages.text,
# Claim.text и цитата остаются дословными.

#: Число с необязательным знаком: 13,5; 3,5; 0,5; 4,8; 0,25; 150.
#: Слитая с буквами запись («МКТ-163») числом показа не считается.
_NUMBER_RE = re.compile(r"(?<![А-Яа-яЁёA-Za-z])[+\-\u2212]?\d+(?:[.,]\d+)?")

#: Единица сразу после числа. OCR-варианты («кгс/см?», «кго/см?») сводит
#: показ-нормализация в :func:`_display_key`.
_UNIT_RE = re.compile(
    r"(?<=\d)\s*\)?\s*(кг[сcоo0]/см\??[²2]?|кг/см\??[²2]?|л/ч|км/ч|об/мин|"
    r"мм|см|°\s?[cсC]|%|мин|Н|с)(?![а-яёa-z])",
    re.I)
#: Обозначение с дефисом и цифрой: БСПИ-4-2, ТВ3-117, Д-1263.
_DESIGNATION_RE = re.compile(
    r"\b[А-ЯЁA-Z]{1,}[А-ЯЁA-Z0-9]*(?:-[А-ЯЁA-Z0-9]+)+\b", re.I)
#: Код системы/детали: 065.60.00, 078.00.5700.
_CODE_RE = re.compile(r"\b\d{2,3}\.\d{2}\.\d{2}(?:\.\d{2,4})?\b")
#: Номер пункта («2.3.16», «2.3.16.1») — не число показа, не сверяется.
_SECTION_RE = re.compile(r"\b\d{1,2}(?:\.\d{1,2}){2,}\b")


def display_elements(text: str) -> list[str]:
    """К-3: числа, единицы и обозначения из текста показа.

    Коды систем («065.60.00») и номера пунктов («2.3.16.») отбрасываются:
    код сверяется как обозначение целиком, номер пункта числом ответа не
    является. Порядок — как в тексте, без повторов.
    """
    if not text:
        return []
    body = _SECTION_RE.sub(" ", _CODE_RE.sub(" ", text))
    found: list[tuple[int, str]] = []
    for match in _CODE_RE.finditer(text):
        found.append((match.start(), match.group(0)))
    for match in _DESIGNATION_RE.finditer(body):
        token = match.group(0)
        if any(char.isdigit() for char in token):
            found.append((match.start(), token))
    for match in _NUMBER_RE.finditer(body):
        token = match.group(0)
        if token.startswith("+"):
            token = token[1:]
        found.append((match.start(), token))
    for match in _UNIT_RE.finditer(body):
        found.append((match.start() + len(match.group(0))
                      - len(match.group(1)), match.group(1)))
    found.sort(key=lambda pair: pair[0])
    elements: list[str] = []
    for _position, token in found:
        token = token.strip()
        if token and token not in elements:
            elements.append(token)
    return elements


@dataclass
class DisplayCheck:
    """К-3: результат сверки одного текста показа с доказательством."""

    text: str
    removed: bool
    reason: str


def _display_key(text: str) -> str:
    """Ключ сверки показа: показ-нормализация единиц + нормализация поиска.

    ``display_normalize`` сводит OCR-варианты единиц («кгс/см?»,
    «кго/см?», «кгс/см2») к «кгс/см²»; ``normalize_for_search`` — та же
    нормализация, что у :func:`verify_citations` (регистр, «ё», пробелы).
    Дополнительно снимаются незначащие различия записи: запятая и точка в
    числе, «плюс»/«минус», латинская и кириллическая «c» в «°C». Работает
    по копии — исходный текст не меняется.
    """
    from pdfgraph.humanize import display_normalize

    key = normalize_for_search(display_normalize(text or ""))
    # «кгс/см²» после показ-нормализации может дать «кгс/см22»: свернуть
    # хвост и свести «кг/см²» к тому же ключу (условие К-3: OCR-варианты).
    key = re.sub(r"кгс?/см2+", "кгс/см2", key.replace("²", "2"))
    key = re.sub(r"\bминус\s*", "-", key)
    key = re.sub(r"\bплюс\s*", "", key)
    key = key.replace("+", "")
    key = re.sub(r"(?<=\d),(?=\d)", ".", key)
    return key.replace("°с", "°c")



def _missing_elements(text: str, pool: str) -> list[str]:
    """Элементы текста, которых нет в нормализованном доказательстве."""
    missing: list[str] = []
    for element in display_elements(text):
        key = _display_key(element)
        if key and key not in pool:
            missing.append(element)
    return missing


#: Предел длины записи причины: пункт показа бывает длинным.
_REASON_TEXT_CHARS = 120



def verify_display(answer_text: str, display: dict, claims: list,
                   page_text: str = ""
                   ) -> tuple[dict | None, list[DisplayCheck]]:
    """К-3: сверка чисел, единиц и обозначений показа с доказательством.

    Пул доказательства: ``Claim.text`` всех пунктов ответа,
    ``display["quote"]`` и дословный ``pages.text`` листа (``page_text``;
    humanize передаёт текст показываемого листа и листов доказательств).
    Нормализация — как у :func:`verify_citations` плюс показ-нормализация
    единиц; сравниваются только копии, дословные тексты не меняются.

    Пункт, где элемент не подтверждён, из показа удаляется; причина
    попадает в возвращаемый список и в лог. ``answer_text`` проверяется
    тем же пулом: причина пишется в отчёт, текст абзаца не меняется
    (``Claim.answer_text`` — контракт выдачи, не слой показа). Если сняты
    все пункты и пояснения (``note``) нет, возвращается ``None`` — рендер
    падает назад на сниппет.
    """
    items = list(display.get("items") or [])
    parts = [claim.text for claim in claims if getattr(claim, "text", "")]
    parts.append(str(display.get("quote") or ""))
    parts.append(page_text or "")
    pool = "\n".join(_display_key(part) for part in parts if part)

    checks: list[DisplayCheck] = []
    kept: list[str] = []
    for item in items:
        missing = _missing_elements(item, pool)
        if not missing:
            kept.append(item)
            continue
        reason = "нет в цитате или на листе: " + ", ".join(missing)
        checks.append(DisplayCheck(text=item, removed=True, reason=reason))
        logger.warning("показ: пункт убран (%s): %s", reason,
                       item[:_REASON_TEXT_CHARS])
    if answer_text:
        missing = _missing_elements(answer_text, pool)
        if missing:
            reason = "нет в цитате или на листе: " + ", ".join(missing)
            checks.append(DisplayCheck(text=answer_text, removed=False,
                                       reason=reason))
            logger.warning("показ: абзац ответа — %s", reason)

    filtered = dict(display)
    filtered["items"] = kept
    if items and not kept and not filtered.get("note"):
        return None, checks
    return filtered, checks


# --- К-69: проверка вывода по тексту найденных листов -------------------------
#
# Инвариант .clinerules §1 п.8: вывод для человека не добавляет фактов,
# которых нет на процитированных листах; числа, обозначения и единицы
# сверяются с текстом листов. Сверка идёт тем же ключом, что и показ
# (`_display_key`: запятая/точка, склейка OCR-переносов, единицы), чтобы
# число «3,5» и «3.5» считались одним.

#: К-69 (доработка после попытки 1): белый список единиц вывода. За основу
#: взят :data:`_UNIT_RE` с OCR-вариантами; добавлены единицы, которыми
#: инженер пишет величины на листах (Н·м, МПа, кПа, В, А, Гц, чел.ч., °С).
#: Слово после числа, которого нет в списке («1 кн», «1 для», «2 описан»),
#: значением не считается — иначе честный вывод отбраковывается.
_UNIT_WORDS = (
    # давление
    r"кг[сcоo0]?\s*/\s*см\^?[²2]?|кгс\s*/\s*м\^?[²2]?|кг/м\^?[²2]?"
    r"|мм\s*рт\.?\s*ст\.?|МПа|кПа|гПа|Па|бар|ати|ата"
    # сила, момент, масса
    r"|кгс|кг|Н\s*[·.]?\s*м|Н·м|Нм|кН|даН"
    # частота, время, скорость
    r"|Гц|кГц|об\s*/\s*мин|об/мин|мин|с|ч|чел\.?\s*ч\.?|чел\.ч"
    r"|л\s*/\s*ч|л/мин|л|км\s*/\s*ч|м\s*/\s*с"
    # длина, площадь, объём, температура, проценты
    r"|мм|см|м|м2|м²|°\s*[cсC]|º\s*[cсC]|°|%|процент(?:а|ов|ы)?"
    # электричество, мощность
    r"|В|кВ|А|мА|кВт|Вт|л\.?\s*с\.?"
)
#: Значение вывода: число (необязательный знак, допуск «±») + единица из
#: белого списка. Голое число без единицы значением не считается
#: (дефект 4 попытки 1): «лист 47», «кн.1», «2 описан» — не факты.
_NUMBER_UNIT_RE = re.compile(
    r"(?<![А-Яа-яЁёA-Za-z0-9.,])[+\-\u2212]?(?:\d+(?:[.,]\d+)?)"
    r"(?:\s*(?:±|\+-|\+/-)\s*\d+(?:[.,]\d+)?)?"
    r"\s*(?:" + _UNIT_WORDS + r")(?![А-Яа-яЁёA-Za-z])",
    re.I)
#: Дата: «13.12.2024», «12.2024», «2024-12-13» — ссылка, не значение.
_DATE_RE = re.compile(
    r"(?<!\d)\d{1,2}\.\d{1,2}\.\d{2,4}(?!\d)"
    r"|(?<!\d)\d{1,2}\.\d{4}(?!\d)"
    r"|(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
#: Код книги/раздела в выводе: «078.00.5700», «078.00.57.00», «00.5700».
#: Шире :data:`_CODE_RE`: модель обрезает код («00.5700 РЭ») либо пишет
#: четыре группы — обломок не должен доходить до проверки.
_BOOK_CODE_RE = re.compile(
    r"(?<![\d.])\d{2,3}(?:\.\d{2,4}){1,3}(?![\d])")
#: Одиночный хвост адреса («-04», «–12») — часть ссылки, не значение.
_ADDRESS_TAIL_RE = re.compile(r"(?<![\dА-Яа-яЁё])[-\u2013\u2014]\d{1,4}(?![\d])")
#: Код документа-источника: «Д-1594», «Д-1697», «Д-1594-04» — «Доп. к РТЭ
#: Д-1594 кн. 1», ссылка на издание, а не обозначение агрегата. Слева от
#: «Д» нет буквы, справа после дефиса — не менее четырёх цифр: агрегаты
#: «Д-1263», «ИД-8», «ДУС-99», «ИМ-47», «ТВ3-117» под правило не попадают.
_DOC_CODE_RE = re.compile(
    r"(?<![А-Яа-яЁёA-Za-z])Д\s?-\s?\d{4,}(?:[-\s]\d{1,3}(?![\d]))*", re.I)

#: Подпись ссылки: «кн.1», «книга 2», «лист 47», «изм. от 13.12.2024»,
#: «РЭ», «рис. 3», «табл. 2», «п. 2.3.16» — указатели на лист и издание.
_REFERENCE_RE = re.compile(
    r"(?:кн\.|книг[а-яё]*|лист[а-яё]*|стр\.|с\.\s*\d|изм\.?|ред\.|РЭ|РТЭ|ЛЭ"
    r"|рис\.|табл\.|п\.|пп\.|прил\.|сер\.|гл\.|часть)"
    r"(?:\s*(?:от|№|N)?\s*\d*(?:[.,]\d+)*)?", re.I)


def _strip_references(text: str) -> str:
    """Убрать из текста вывода ссылки и служебные обозначения (К-69)."""
    body = _DATE_RE.sub(" ", text)
    body = _REFERENCE_RE.sub(" ", body)
    body = _DOC_CODE_RE.sub(" ", body)
    body = _BOOK_CODE_RE.sub(" ", body)
    body = _SECTION_RE.sub(" ", body)
    body = _ADDRESS_TAIL_RE.sub(" ", body)
    return body


def _value_tokens(text: str) -> list[str]:
    """К-69: инженерные значения из вывода модели.

    Проверяются только значения, которые можно найти на листе: число с
    единицей из белого списка (:data:`_NUMBER_UNIT_RE`) и обозначение с
    цифрой («ДУС-Т», «ИМ-47», «ТВ3-117»). Справочные элементы — даты,
    коды книг, «лист N», «кн. N», «изм. от …» — ссылки на лист и издание,
    а не факты, и из текста вырезаются до извлечения
    (:func:`_strip_references`). Голое число без единицы значением не
    считается: в выводе это почти всегда номер пункта или листа.
    """
    if not text:
        return []
    body = _strip_references(text)
    found: list[str] = []
    number_spans: list[tuple[int, int]] = []
    for match in _NUMBER_UNIT_RE.finditer(body):
        token = " ".join(match.group(0).split())
        number_spans.append(match.span())
        if token and token not in found:
            found.append(token)
    for match in _DESIGNATION_RE.finditer(body):
        token = match.group(0)
        if not any(char.isdigit() for char in token):
            continue
        # Число с единицей — одно значение: «4,8 кгс/см²» уже учтено.
        if any(start <= match.start() < end for start, end in number_spans):
            continue
        if token not in found:
            found.append(token)
    return found


def _value_confirmed(token: str, page_texts: list[str],
                     pool: str) -> bool:
    """К-69: значение подтверждается текстом листов пула.

    Число с единицей сверяется ключом показа (:func:`_display_key`:
    запятая/точка, OCR-варианты единиц). Обозначение — через
    :func:`pdfgraph.gates._designator_in_text`: он приравнивает
    OCR-двойники «З» ↔ «3» и латиницу ↔ кириллицу, поэтому «ТВ3-117»
    находится на листе, где OCR записал «ТВЗ-117».
    """
    from pdfgraph.gates import _designator_in_text

    key = _display_key(token)
    if key and key in pool:
        return True
    if not any(char.isdigit() for char in token):
        return False
    for page in page_texts:
        if not page:
            continue
        if token.lower() in page.lower():
            return True
        if _designator_in_text(page, token):
            return True
    return False


def find_unverified_values(answer_text: str, page_texts: list[str] | str
                           ) -> list[str]:
    """К-69: значения вывода, которых нет в тексте листов.

    Пул — объединённый дословный текст листов, на которых построён вывод,
    плюс номера этих листов: «см. лист 47» и «(РТЭ кн.1, лист 47)» —
    ссылки на сами листы, а не факты, которых на листах нет.
    Пустой список означает «все числа и обозначения подтверждены».
    Сравнение — по копиям: исходные тексты не меняются.
    """
    if isinstance(page_texts, str):
        page_texts = [page_texts]
    pages = [text for text in page_texts if text]
    pool = "\n".join(_display_key(text) for text in pages)
    missing: list[str] = []
    for token in _value_tokens(answer_text):
        if not _value_confirmed(token, pages, pool):
            missing.append(token)
    return missing

