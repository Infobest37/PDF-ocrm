"""К-59: память исправлений — отзыв инженера поднимает правильный лист.

Форма «Это не то» (Ф2.11) пишет промахи в ``feedback.jsonl` рядом с
базой, включая необязательный ``correct_sheet`` формата
«<document> л. N». До К-59 журнал только копился «для разбора». Теперь
при повторном вопросе запомненный лист становится лидером ответа с
дословной цитатой с этого листа — проверка цитат работает без
изменений, а первый пункт помечается «Уточнено по отзыву инженера».

Совпадение вопроса (К-60): сначала точное (после
``normalize_for_search``: регистр и ё неважны), затем нечёткое по
набору содержательных слов — перестановка слов, словоформы
(«подключился») и опечатка в одну букву («наемный») ловятся; живой
тест 29.11 показал, что точное совпадение такие вопросы пропускает.

Память не пишет в базу: ``graph.db`` не меняется, журнал — только
читается. Отказ превращается в ответ, уточнение (Ф1.4) и выбор книги
двигателя (К-21) память не трогает.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from pdfgraph.answer import Answer, Claim, collect_neighbors
from pdfgraph.query import Fragment
from pdfgraph.store import Store
from pdfprepare.normalize import normalize_for_search

logger = logging.getLogger(__name__)

#: Пометка первого пункта, поднятого памятью (К-59).
MARKER = "Уточнено по отзыву инженера"

#: correct_sheet из веб-формы Ф2.11: «<document> л. N»; живые записи
#: пишут и «лист N», и с хвостом «· код 028.00.00» (feedback.jsonl
#: 19.11.2026). Если листа в поле нет, пробуем комментарий
#: («страница 39», запись от 05.11.2026).
_CORRECT_SHEET_RE = re.compile(
    r"^(?P<doc>.+?)\s+(?:л\.|лист|стр\.?)\s*(?P<page>\d+)"
    r"(?:\s*[·—–-].*)?$")
_COMMENT_PAGE_RE = re.compile(r"(?:страниц\w*|лист|л\.)\s*(\d+)")

#: Сколько символов дословного текста листа несёт цитата памяти.
#: 1200 — на листах-таблицах дефектов действия («Замените
#: предохранитель…») идут ниже заголовка дефекта (живая приёмка 29.11).
_SNIPPET_LEN = 1200


@dataclass
class Correction:
    """Запомненное исправление: вопрос → правильный лист."""

    question: str
    document: str
    page: int
    comment: str = ""


def parse_correct_sheet(text: str | None,
                        comment: str | None = None) -> tuple[str, int] | None:
    """Разобрать «<document> л./лист N» из формы; мусор → None.

    Лист может быть только в комментарии («страница 39») — берём оттуда.
    """
    if not text:
        return None
    match = _CORRECT_SHEET_RE.match(text.strip())
    if match:
        return match.group("doc").strip(), int(match.group("page"))
    if comment:
        page_match = _COMMENT_PAGE_RE.search(comment)
        if page_match and text.strip():
            return text.strip(), int(page_match.group(1))
    return None


def load_corrections(db_path: str) -> dict[str, Correction]:
    """Память из feedback.jsonl рядом с базой; журнала нет → пусто.

    Ключ — нормализованный вопрос; последняя запись журнала побеждает
    (последнее исправление инженера важнее).
    """
    path = Path(db_path).with_name("feedback.jsonl")
    if not path.is_file():
        return {}
    corrections: dict[str, Correction] = {}
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            sheet = parse_correct_sheet(entry.get("correct_sheet"),
                                        entry.get("comment"))
            question = (entry.get("question") or "").strip()
            if sheet is None or not question:
                continue
            corrections[normalize_for_search(question)] = Correction(
                question=question, document=sheet[0], page=sheet[1],
                comment=entry.get("comment") or "")
    return corrections


# --- нечёткое совпадение вопроса (К-60) ---------------------------------------

#: Служебные слова вопроса — не несут темы и в покрытие не идут.
#: «не» в список не входит: оно меняет смысл («подключается» /
#: «не подключается») и сверяется отдельно (правило полярности).
_STOPWORDS = frozenset({
    "а", "бы", "быть", "был", "была", "будет", "в", "во", "где", "для",
    "до", "есть", "если", "же", "и", "из", "или", "их", "к", "как",
    "какая", "какие", "каков", "какое", "какой", "когда", "куда", "ли",
    "можно", "на", "надо", "нужен", "нужна", "нужно", "нужны", "о",
    "об", "от", "по", "почему", "при", "с", "сколько", "со", "такой",
    "у", "чего", "что", "чтобы", "это", "зачем", "делать", "сделать",
})

#: Порог покрытия: доля совпавших содержательных слов от большего
#: вопроса. 0.75 пропускает перестановку с одной заменой и отсекает
#: чужие вопросы (живой тест 29.11: 5/5 и 4/5 — тема, 1/5 — чужой).
_COVERAGE = 0.75

#: Минимум совпавших содержательных слов — защита от случайного
#: совпадения на коротких вопросах.
_MIN_MATCHED = 3

#: Короткий токен-префикс: «бак» ловит «баки» (минимум 3 буквы).
_MIN_PREFIX = 3

#: Общий префикс для словоформ с разными суффиксами: «подключается» и
#: «подключился» совпадают по основе «подключ» (7 знаков).
_MIN_STEM = 6

#: Опечатка (Левенштейн ≤ 1) проверяется только для слов от 5 букв:
#: короткие («бак»/«баг») должны совпадать точно или префиксом.
_MIN_TYPO_LEN = 5

_TOKEN_RE = re.compile(r"[0-9a-zа-я]+")


def _content_tokens(normalized: str) -> list[str]:
    """Содержательные слова нормализованного вопроса (без служебных)."""
    return [token for token in _TOKEN_RE.findall(normalized)
            if token not in _STOPWORDS]


def _levenshtein_at_most_one(a: str, b: str) -> bool:
    """True, если слова различаются не более чем на одну букву."""
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = j = edits = 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i += 1
            j += 1
            continue
        edits += 1
        if edits > 1:
            return False
        if len(a) == len(b):
            i += 1
        j += 1
    return True


def _tokens_match(a: str, b: str) -> bool:
    """Совпадение слов: точное, префикс, общая основа или опечатка."""
    if a == b:
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) >= _MIN_PREFIX and long_.startswith(short):
        return True
    common = 0
    for ca, cb in zip(a, b):
        if ca != cb:
            break
        common += 1
    if common >= _MIN_STEM:
        return True
    return min(len(a), len(b)) >= _MIN_TYPO_LEN and \
        _levenshtein_at_most_one(a, b)


def _match_score(stored: list[str], query: list[str]) -> tuple[int, int]:
    """(совпавшие слова, слов в большем вопросе); «не» должно быть в обоих."""
    if ("не" in stored) != ("не" in query):
        return 0, 0
    matched = sum(1 for token in stored
                  if any(_tokens_match(token, other) for other in query))
    return matched, max(len(stored), len(query))


def find_correction(corrections: dict[str, Correction],
                    question: str) -> Correction | None:
    """Запись памяти для вопроса: точное совпадение, затем нечёткое.

    Нечёткое: покрытие содержательных слов ≥ ``_COVERAGE`` и не меньше
    ``_MIN_MATCHED`` совпадений. Из нескольких записей берётся лучшая,
    при равенстве — последняя в журнале (как точное совпадение в К-59).
    """
    normalized = normalize_for_search(question)
    exact = corrections.get(normalized)
    if exact is not None:
        return exact
    query_tokens = _content_tokens(normalized)
    if len(query_tokens) < _MIN_MATCHED:
        return None
    best: Correction | None = None
    best_score = (0, 0)
    for correction in corrections.values():
        stored_tokens = _content_tokens(
            normalize_for_search(correction.question))
        if len(stored_tokens) < _MIN_MATCHED:
            continue
        score = _match_score(stored_tokens, query_tokens)
        if score[0] >= _MIN_MATCHED and score[0] >= _COVERAGE * score[1] \
                and score >= best_score:
            best, best_score = correction, score
    return best


def _resolve_document(store: Store, document: str) -> str:
    """Живые записи обрывают имя файла без «.pdf» (05.11.2026) —
    пробуем точное имя, затем с суффиксом."""
    if store.has_document(document):
        return document
    with_pdf = document + ".pdf"
    if store.has_document(with_pdf):
        return with_pdf
    return document


def _anchor_window(text: str) -> tuple[str, int, int]:
    """Дословное окно цитаты: от строки с формулой назначения, иначе —
    от начала листа. Срез pages.text без правок (проверка цитат —
    нормализованное вхождение, verify.py)."""
    from pdfgraph.humanize import _PURPOSE_TIER1_RE, _PURPOSE_TIER2_RE

    match = _PURPOSE_TIER1_RE.search(text) or _PURPOSE_TIER2_RE.search(text)
    start = text.rfind("\n", 0, match.start()) + 1 if match else 0
    end = min(len(text), start + _SNIPPET_LEN)
    newline = text.rfind("\n", start, end)
    if newline > start + _SNIPPET_LEN // 2:
        end = newline
    return text[start:end], start, end


def _display_clean(text: str) -> str:
    """Показ цитаты памяти: склеены OCR-переносы «сиг-\\nнал» → «сигнал»,
    пустые строки убраны. Только для answer_text — Claim.text (цитата
    для проверки) остаётся дословным срезом листа."""
    glued = re.sub(r"-\s*\n\s*", "", text)
    lines = [line.strip() for line in glued.splitlines()]
    return "\n".join(line for line in lines if line)


def apply_correction(store: Store, question: str, answer: Answer,
                     correction: Correction) -> Answer:
    """Запомненный лист — лидером с дословной цитатой и пометкой.

    Ответ не меняется (возвращается тот же объект), если: уточнение или
    выбор книги двигателя; листа/текста нет в базе; лист уже лидер.
    """
    if answer.clarification or answer.engine_choice:
        return answer
    document = _resolve_document(store, correction.document)
    page = correction.page
    if answer.fragments and not answer.refusal and \
            (answer.fragments[0].document, answer.fragments[0].page) == \
            (document, page):
        return answer
    text = store.page_text(document, page)
    if not text.strip():
        logger.warning("К-59: лист из отзыва не найден: %s л. %s",
                       document, page)
        return answer

    snippet, start, end = _anchor_window(text)
    system_code, subsystem_code = store.page_codes(document, page)
    leader_score = answer.fragments[0].score + 1.0 \
        if answer.fragments else 1.0
    fragment = Fragment(document=document, page=page,
                        system_code=system_code,
                        subsystem_code=subsystem_code,
                        snippet=snippet, char_start=start, char_end=end,
                        score=leader_score, kind="text")

    note = (f"{MARKER}: правильный лист — {document}, лист {page}.")
    if correction.comment:
        note += f" Комментарий инженера: {correction.comment}"
    # Показ — очищенное окно листа (переносы склеены, пустые строки
    # убраны); якорь окна уже стоит на формуле назначения или на начале
    # листа-дефекта. lead_paragraph не подходит: на таблице дефектов он
    # брал только заголовок-симптом (слова вопроса), а действия
    # («Замените предохранитель…») терялись — живая приёмка 29.11.
    # Цитата (Claim.text) при этом дословная.
    claims = [Claim(text=snippet, evidence=[0],
                    answer_text=f"{note}\n{_display_clean(snippet)}")]
    # Ошибочные пункты убираем целиком: инженер указал, что правильный
    # ответ — этот лист, а старый текст внизу только путает (живая
    # приёмка 29.11). Соседние листы считаются по запомненному листу.
    return Answer(question=answer.question, claims=claims,
                  fragments=[fragment], refusal=False, reason="",
                  neighbors=collect_neighbors(store, [fragment]),
                  applicability_warning=answer.applicability_warning)


def apply_memory(store: Store, db_path: str, question: str,
                 answer: Answer) -> Answer:
    """Применить память исправлений к готовому ответу (CLI и веб)."""
    correction = find_correction(load_corrections(db_path), question)
    if correction is None:
        return answer
    return apply_correction(store, question, answer, correction)
