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

