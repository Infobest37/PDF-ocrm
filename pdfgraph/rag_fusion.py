"""Optional RAG-Fusion retrieval and citation-grounded answer synthesis.

Free-text questions are paraphrased by a local/remote LLM, every variant is
searched through the ordinary :func:`pdfgraph.query.search` branch logic,
and the per-query rankings are fused with RRF (Cormack et al., ``k=60``) so
a sheet that several phrasings agree on rises to the top. Design notes:

* **Provider fallback, never a crash.** Query expansion uses the QSettings
  profile (aitunnel.ru's OpenAI-compatible endpoint) when a key is present,
  otherwise local Ollama (``PDFGRAPH_OLLAMA_MODEL``). Only stdlib
  ``urllib.request`` is used. Expansion falls back to ``[question]`` on any
  provider/HTTP/JSON/empty-reply failure.
* **Scores stay honest.** ``rrf_fuse`` orders fragments by the fused RRF
  value but returns the original ``Fragment`` instances: the highest *search*
  score seen for a ``(document, page)`` is kept, ``.score`` is never replaced
  by an RRF number, so ``answer.build_answer``'s ``min_score`` keeps its
  calibrated meaning (0.35 against BM25-normalised scores).
* **Code queries bypass the LLM.** A normalized ATA code already selects
  exact sheets; paraphrasing adds latency and noise, so ``rag_search`` runs
  one ordinary ``search`` for them.
* **One fusion policy (Ф1.1).** The per-variant rag_search fusion and the
  two-channel hybrid fusion (:func:`fuse_hybrid`) share one config: ``k``
  (:func:`effective_fusion_k`, default 10 — при k=60 первые ранги каналов
  почти не различаются) and the exact-branch boost
  (:func:`effective_exact_boost`, default 0.05).

The module is imported lazily from :func:`pdfgraph.answer.build_answer` only
when ``use_rag_fusion=True``, keeping the default retrieval path free of it.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from typing import TYPE_CHECKING
from collections.abc import Callable
from dataclasses import dataclass
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError

from pdfprepare.codes import normalize_code
from pdfprepare.normalize import normalize_for_search
from pdfgraph.gates import (
    _designator_in_text,
    _number_in_text,
    question_designators,
    question_significant_numbers,
)
from pdfgraph.query import (
    Fragment,
    effective_search_mode,
    search,
    vector_search,
)
from pdfgraph.store import Store

if TYPE_CHECKING:
    from pdfgraph.gui.settings import LLMSettings

#: Hard cap the brief pins: the request blocks the GUI thread.
REQUEST_TIMEOUT_SECONDS = 10
LLM_TIMEOUT_SECONDS = 30
DEFAULT_429_RETRY_SECONDS = 5
#: К-69: паузы перед дополнительными попытками при HTTP 503 (диагностика
#: 01.12.2026: 9 сбоев 503 на старте серии из 100 вызовов). Порядок —
#: две попытки: 3 с, затем 8 с; ``Retry-After`` сервера главнее.
LLM_503_RETRY_SECONDS = (3.0, 8.0)
OLLAMA_GENERATE_URL = "http://localhost:11434/api/generate"
#: RRF damping constant from the original paper.
#: RRF-константа оригинальной статьи — дефолт прямых вызовов :func:`rrf_fuse`;
#: канальное слияние Ф1.1 берёт k из :func:`effective_fusion_k`.
RRF_K = 60

#: Конфиг слияния каналов гибридного поиска (карточка Ф1.1).
#: k слияния каналов: env старше дефолта, читается при каждом вызове;
#: k=60 сглаживает каналы настолько, что первый и пятый ранги почти
#: не различаются — при четырёх-пяти каналах берётся меньший k.
FUSION_K_ENV = "PDFGRAPH_FUSION_K"
DEFAULT_FUSION_K = 10
#: Буст листов точной ветки (код/партномер): не тонут в семантике.
EXACT_BOOST_ENV = "PDFGRAPH_EXACT_BOOST"
DEFAULT_EXACT_BOOST = 0.05
#: Виды фрагментов точных веток — чей kind получает буст.
EXACT_KINDS = ("code", "part")
#: Глубина выдачи КАЖДОГО канала до слияния: ранги глубже топ-N
#: участвуют в слиянии; отсечение топ-N — только после него.
FUSION_CHANNEL_DEPTH = 50
#: Вес слагаемого конкретики (Ф1.5): слитая оценка листа пополняется
#: на ``WEIGHT * specificity``, specificity = (найденные числа
#: вопроса + найденные обозначения) / (все числа и обозначения
#: вопроса); числа из обозначений техники исключаются тем же
#: правилом гейтов. Дефолт 0.0 — выключено, выдача прежняя
#: байт-в-байт; env старше дефолта, читается при каждом вызове.
SPECIFICITY_WEIGHT_ENV = "PDFGRAPH_SPECIFICITY_WEIGHT"
#: Значение выбрано замером сетки Ф1.5 (reports/weights_grid_f15.md):
#: минимальный вес, дающий максимум hit_at_5 (0.6786 против 0.6429 при
#: выключенном слагаемом), при false_on_found = 0.000 и уточнений на
#: корпусе 0; веса 0.1 и 0.2 дают ту же метрику — берётся минимальный.
DEFAULT_SPECIFICITY_WEIGHT = 0.05
#: Ф1.5: слагаемое получают только верхние листы слияния (карточка:
#: «для каждого листа топ-20»); ключи глубже не переранжируются.
SPECIFICITY_TOP_N = 20
#: Функция (document, page) -> доля конкретики вопроса на листе
#: в [0.0..1.0]; вопрос без конкретики — None.
SpecificityFn = Callable[[str, int], float]


def _env_float(env_name: str, default: float) -> float:
    """Число из env при каждом вызове; мусор, inf/nan и минус — дефолт.

    Стиль :func:`pdfgraph.embedding.effective_min_cosine`: правка видна
    без перезапуска, а опечатка в переменной окружения не ломает выдачу.
    """
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if math.isnan(value) or math.isinf(value) or value < 0.0:
        return default
    return value


def effective_fusion_k() -> float:
    """k RRF-слияния каналов: PDFGRAPH_FUSION_K, иначе
    DEFAULT_FUSION_K."""
    return _env_float(FUSION_K_ENV, DEFAULT_FUSION_K)


def effective_exact_boost() -> float:
    """Буст точных веток: PDFGRAPH_EXACT_BOOST, иначе
    DEFAULT_EXACT_BOOST."""
    return _env_float(EXACT_BOOST_ENV, DEFAULT_EXACT_BOOST)


def effective_specificity_weight() -> float:
    """Вес слагаемого конкретики (Ф1.5): PDFGRAPH_SPECIFICITY_WEIGHT,
    иначе DEFAULT_SPECIFICITY_WEIGHT."""
    return _env_float(SPECIFICITY_WEIGHT_ENV, DEFAULT_SPECIFICITY_WEIGHT)


def make_specificity_fn(store: Store,
                        question: str) -> SpecificityFn | None:
    """Функция (document, page) -> доля конкретики вопроса на листе.

    Конкретика вопроса: значимые числа (вне обозначений техники —
    то же правило, что в гейтах,
    :func:`pdfgraph.gates.question_significant_numbers`) и
    обозначения (:func:`pdfgraph.gates.question_designators`).
    Доля = (найденные числа + найденные обозначения) / (все числа
    и обозначения); вхождение проверяется правилами гейтов
    (:func:`pdfgraph.gates._number_in_text`,
    :func:`pdfgraph.gates._designator_in_text`) по полному тексту
    листа. Вопрос без конкретики — ``None``: слагаемое
    неприменимо, порядок слияния не меняется.
    """
    numbers = question_significant_numbers(question)
    designators = question_designators(question)
    total = len(numbers) + len(designators)
    if not total:
        return None

    def specificity(document: str, page: int) -> float:
        """Доля конкретики вопроса, найденной на листе."""
        text = store.page_text(document, page)
        if not text:
            return 0.0
        found = sum(1 for number in numbers
                    if _number_in_text(text, number))
        found += sum(1 for designator in designators
                     if _designator_in_text(text, designator))
        return found / total

    return specificity


logger = logging.getLogger(__name__)

_PROMPT_TEMPLATE = (
    "Ты помогаешь искать сведения в технической документации вертолёта "
    "Ми-8МТВ. Переформулируй вопрос «{question}» {n} другими способами, "
    "сохраняя смысл: используй синонимы и термины авиационной техники."
    " Каждое переформулирование напиши с новой строки, без пояснений."
    " Ответ дай только списком вариантов. Вопрос: {question}"
)

# Response parsing: LLMs love numbered/bulleted lists. Markers are stripped,
# blanks/duplicates/the original question itself are dropped, the list is
# capped at ``n``. A dot requires following whitespace ("3.023" stays intact);
# ")" and "、" may run straight into the text ("2)Вариант").
_NUMBER_MARKER_RE = re.compile(r"^\s*\d{1,2}(?:\.\s+|[)、]\s*)")
_BULLET_MARKER_RE = re.compile(r"^\s*[-*•·–—]\s+")


def _match_key(text: str) -> str:
    """Case/whitespace-insensitive identity used for dedupe and comparison
    with the original question."""
    return " ".join(text.split()).casefold()


def _clean_line(line: str) -> str:
    """Strip a leading list marker from one response line."""
    line = _NUMBER_MARKER_RE.sub("", line, count=1)
    line = _BULLET_MARKER_RE.sub("", line, count=1)
    return line.strip()


def _parse_variants(text: str, question: str, n: int) -> list[str]:
    """Collect up to ``n`` distinct non-empty paraphrases from a reply."""
    seen = {_match_key(question)}
    variants: list[str] = []
    for line in (text or "").splitlines():
        cleaned = _clean_line(line)
        if not cleaned:
            continue
        key = _match_key(cleaned)
        if key in seen:
            continue
        seen.add(key)
        variants.append(cleaned)
        if len(variants) >= n:
            break
    return variants


def _post_json(url: str, payload: dict, headers: dict,
               timeout: int = REQUEST_TIMEOUT_SECONDS) -> dict:
    """POST ``payload`` as JSON and decode the JSON answer."""
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
    return json.loads(raw.decode("utf-8"))


def _ollama_reply(prompt: str, model: str) -> str:
    body = _post_json(OLLAMA_GENERATE_URL, {
        "model": model,
        "prompt": prompt,
        "stream": False,
    }, {})
    text = body.get("response")
    return text if isinstance(text, str) else ""


def _is_truncated(body: dict) -> bool:
    """Обрыв ответа по лимиту: ``finish_reason == "length"`` у первого выбора."""
    choices = body.get("choices") or []
    if not choices:
        return False
    return choices[0].get("finish_reason") == "length"


def _content_of(body: dict) -> str:
    """Текст ответа модели или пустая строка, если его нет."""
    choices = body.get("choices") or []
    if not choices:
        return ""
    message = choices[0].get("message") or {}
    content = message.get("content")
    return content if isinstance(content, str) else ""


def _call_llm(settings: LLMSettings, messages: list[dict]) -> str:
    """Call the configured OpenAI-compatible provider (aitunnel by default).

    Credentials are supplied only by the GUI's QSettings profile; this
    function never reads an API-key environment variable. Provider failures
    raise ``RuntimeError`` so the calling operation can choose its fallback.

    К-66: пустой ответ и обрыв по лимиту (``finish_reason="length"``) —
    недетерминированный результат «думающей» модели, поэтому один такой
    ответ повторяется один раз. Лимит ``max_tokens`` при этом не
    меняется: замер 01.12.2026 показал, что повтор даёт 6/6 ответов при
    0.72 токена на знак, а подъём лимита до 8000 — те же 6/6 при 2.22
    токена на знак, то есть втрое дороже.
    """
    base_url = settings.base_url.strip().rstrip("/")
    if not settings.api_key.strip():
        raise RuntimeError("API-ключ LLM не задан")
    payload = {
        "model": settings.model,
        "messages": messages,
        "temperature": settings.temperature,
        "max_tokens": settings.max_tokens,
    }
    headers = {"Authorization": f"Bearer {settings.api_key}"}
    body: dict = {}
    retried_truncation = False
    # К-69: 503 — временная недоступность сервера, поэтому попытки идут
    # отдельным счётчиком: две дополнительные сверх первой, с паузами
    # LLM_503_RETRY_SECONDS. Повтор 429 и повтор К-66 не затрагиваются.
    retries_503 = 0
    attempt = 0
    while attempt < 2:
        try:
            body = _post_json(
                base_url + "/chat/completions", payload, headers,
                timeout=LLM_TIMEOUT_SECONDS,
            )
            break
        except HTTPError as exc:
            if exc.code == 503 and retries_503 < len(LLM_503_RETRY_SECONDS):
                plan = LLM_503_RETRY_SECONDS[retries_503]
                retries_503 += 1
                delay = _retry_after_seconds(exc, default=plan)
                logger.warning(
                    "К-69: HTTP 503 от LLM — попытка %s/%s через %.0f с",
                    retries_503, len(LLM_503_RETRY_SECONDS), delay)
                time.sleep(delay)
                # Повтор 503 не расходует итерацию: попытки 429/К-66
                # остаются прежними (по две на вызов).
                continue
            if exc.code == 503:
                raise RuntimeError(
                    "LLM API ошибка 503: сервер недоступен,"
                    f" повторов {retries_503} не хватило") from exc
            if exc.code == 429:
                if attempt == 0:
                    time.sleep(_retry_after_seconds(exc))
                    attempt += 1
                    continue
                raise RuntimeError(
                    "429: Rate limit. Подождите и повторите.") from exc
            try:
                provider_body = exc.read().decode("utf-8", "replace").strip()
            except Exception:
                provider_body = ""
            if settings.api_key:
                provider_body = provider_body.replace(settings.api_key,
                                                      "[redacted]")
            detail = provider_body or str(exc)
            raise RuntimeError(f"LLM API ошибка {exc.code}: {detail}") from exc
        except Exception as exc:
            detail = str(exc).replace(settings.api_key, "[redacted]")
            raise RuntimeError(f"LLM API ошибка: {detail}") from exc
        else:
            attempt += 1
    # К-66: один повтор на обрыв по лимиту или пустой ответ.
    if attempt == 0 and not retried_truncation and (
            _is_truncated(body) or not _content_of(body).strip()):
        retried_truncation = True
        logger.debug("К-66: ответ пуст или оборван по лимиту — один повтор")
        body = _post_json(
            base_url + "/chat/completions", payload, headers,
            timeout=LLM_TIMEOUT_SECONDS,
        )
        if _is_truncated(body):
            logger.warning(
                "К-66: ответ модели оборван по max_tokens=%s и после повтора",
                settings.max_tokens)
    content = _content_of(body)
    if not content.strip():
        raise RuntimeError("LLM API вернул пустой ответ")
    return content


def _retry_after_seconds(error: HTTPError,
                         default: float | None = None) -> float:
    """Parse Retry-After seconds/date, defaulting to five seconds.

    К-69: ``default`` — плановая пауза повтора 503 (3 с, затем 8 с);
    без аргумента поведение прежнее (5 с для 429).
    """
    fallback = (float(DEFAULT_429_RETRY_SECONDS) if default is None
                else float(default))
    headers = getattr(error, "headers", None) or getattr(error, "hdrs", None)
    value = headers.get("Retry-After") if headers is not None else None
    if not value:
        return fallback
    try:
        return max(0.0, float(value.strip()))
    except (ValueError, AttributeError):
        try:
            retry_at = parsedate_to_datetime(str(value))
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return fallback


def generate_queries(question: str, n: int = 3,
                     settings: LLMSettings | None = None) -> list[str]:
    """Return up to ``n`` paraphrases of ``question``, or ``[question]``.

    A configured QSettings profile calls aitunnel.ru; absent a key, Ollama on
    ``localhost:11434`` uses ``PDFGRAPH_OLLAMA_MODEL`` (no model configured —
    no network call). Any provider/HTTP/JSON/empty-response failure and an
    empty parsed list fall back to ``[question]``; exceptions never escape.
    """
    prompt = _PROMPT_TEMPLATE.format(question=question, n=max(1, n))
    try:
        if settings is not None and settings.api_key.strip():
            reply = _call_llm(settings, [{
                "role": "system",
                "content": "Переформулируй технический вопрос, сохраняя смысл. "
                           "Верни только варианты: по одному на строку.",
            }, {
                "role": "user",
                "content": prompt,
            }])
        else:
            model = os.environ.get("PDFGRAPH_OLLAMA_MODEL", "").strip()
            if not model:
                logger.debug("no Ollama model configured — question stays as-is")
                return [question]
            reply = _ollama_reply(prompt, model)
        variants = _parse_variants(reply, question, n)
    except Exception as exc:  # provider down, bad JSON, timeout, …
        logger.debug("query expansion failed (%s) — original question only",
                     exc)
        return [question]
    if not variants:
        logger.debug("query expansion empty — original question only")
        return [question]
    logger.debug("expanded %r -> %d variants", question, len(variants))
    return variants


def rrf_fuse(rankings: list[list[Fragment]], k: int = RRF_K,
             boost: float = 0.0,
             boost_kinds: tuple[str, ...] = (),
             spec_weight: float = 0.0,
             spec_fn: SpecificityFn | None = None,
             ranking_weights: list[float] | None = None) -> list[Fragment]:
    """Reciprocal Rank Fusion over ``(document, page)`` keys, ranks from 1.

    Each key accumulates ``1 / (k + rank)`` from every ranking it appears in;
    keys whose fragment kind is in ``boost_kinds`` additionally gain a one-off
    ``boost`` (карточка Ф1.1: лист точной ветки — код или партномер — не
    должен утонуть в семантике). The result is sorted by the fused value
    (descending); ties keep the first-seen order. The returned ``Fragment``
    for a key is the original instance with the maximum *search* ``.score`` —
    scores are never mutated or replaced by RRF values.
    """
    fused: dict[tuple[str, int], float] = {}
    best: dict[tuple[str, int], Fragment] = {}
    boosted: set[tuple[str, int]] = set()
    for index, ranking in enumerate(rankings):
        weight = (ranking_weights[index]
                  if ranking_weights is not None
                  and index < len(ranking_weights) else 1.0)
        for rank, fragment in enumerate(ranking, start=1):
            key = (fragment.document, fragment.page)
            fused[key] = fused.get(key, 0.0) + weight * (1.0 / (k + rank))
            if boost_kinds and fragment.kind in boost_kinds:
                boosted.add(key)
            current = best.get(key)
            if current is None or fragment.score > current.score:
                best[key] = fragment
    for key in boosted:
        fused[key] += boost
    # Ф1.5: слагаемое конкретики — только верхним SPECIFICITY_TOP_N
    # ключам слияния; при весе 0 (или без spec_fn) блок пропускается:
    # тексты листов не читаются и порядок прежний байт-в-байт.
    if spec_weight > 0.0 and spec_fn is not None:
        top = sorted(best, key=lambda key: -fused[key])[
            :SPECIFICITY_TOP_N]
        for key in top:
            fused[key] += spec_weight * spec_fn(*key)
    # dict iteration is insertion-ordered (first-seen) and sorted() is stable,
    # so equal fused scores keep the order in which the keys were first met.
    ordered = sorted(best, key=lambda key: -fused[key])
    return [best[key] for key in ordered]


def fuse_hybrid(lexical: list[Fragment], vector: list[Fragment],
                limit: int = 10,
                spec_fn: SpecificityFn | None = None, *,
                store: Store | None = None,
                question: str | None = None,
                aircraft_type: str | None = None) -> list[Fragment]:
    """RRF-слияние лексического и векторного каналов до отсечения (Ф1.1).

    Лексический список — ранги :func:`pdfgraph.query.search`, векторный —
    :func:`pdfgraph.query.vector_search`; каждый канал отдаётся глубиной
    не ниже ``FUSION_CHANNEL_DEPTH`` (выше топ-N). Слитая оценка = СУММА
    1/(k + ранг) по каналам; ключи точной ветки (kind code/part) получают
    буст; k = :func:`effective_fusion_k`, буст = :func:`effective_exact_boost`.
    Скор фрагментов не перезаписывается. Отсечение топ-``limit`` — только
    после слияния, поэтому лист встречается в топ-5, даже если он был
    только в векторном канале.

    Ф1.16: при переданных ``store`` и ``question`` слитый список перед
    отсечением переранжируется этапом А (:func:`pdfgraph.rerank.
    rerank_coverage` — IDF-покрытие, бонус за числа; только порядок,
    скор и сниппеты не тронуты); выключатель ``PDFGRAPH_RERANK`` возвращает
    порядок байт-в-байт прежний. Без ``store``/``question`` (прежние
    вызовы из тестов и инструментов) переранжирования нет — контракт
    прежний.

    Ф1.19 (этап Б): после этапа А и перед отсечением топ-``TOP_N``
    (:mod:`pdfgraph.crossrerank`) слитого списка пересортируется логитами
    кросс-энкодера (:func:`pdfgraph.crossrerank.rerank_pairs`, модель
    bge-reranker-base); хвост не трогается, при равных логитах прежний
    порядок (устойчивая сортировка). Выключатель ``PDFGRAPH_CROSSRERANK``
    — по умолчанию выключен: флаг выключен или модель недоступна —
    порядок байт-в-байт прежний.

    К-6: вес каждого канала задаётся при его добавлении (параллельный
    список ``weights``), а не по последнему индексу: нормы получают
    ``NORMS_WEIGHT``, алиасы ``TERMS_WEIGHT`` независимо друг от друга.
    Ни норм, ни алиасов — ``ranking_weights=None``, порядок байт-в-байт.
    """
    if limit <= 0:
        return []
    rankings: list[list[Fragment]] = [list(lexical), list(vector)]
    # К-6: веса идут параллельно каналам; вес пишется при добавлении
    # канала, чтобы каналы не делили один слот [-1] (прежний баг: алиасы
    # затирали вес норм, и канал норм шёл с 1.0 вместо NORMS_WEIGHT).
    weights: list[float] = [1.0, 1.0]
    norms_added = False
    terms_added = False
    # Ф1.23а: третий канал — FTS по чанкам (chunks_fts, флаг
    # PDFGRAPH_CHUNK_CHANNEL, по умолчанию выключен). Флаг выключен или
    # нет store/question — канал не добавляется, поведение байт-в-байт.
    if store is not None and question is not None:
        from pdfgraph.query import effective_chunk_channel_enabled
        if effective_chunk_channel_enabled():
            from pdfgraph.query import chunk_search
            rankings.append(chunk_search(store, question,
                                         FUSION_CHANNEL_DEPTH))
            weights.append(1.0)
        # Ф1.24: четвёртый канал — нормы (лист со значением, а не с
        # описанием; флаг PDFGRAPH_NORMS, по умолчанию включён — Б9).
        # Вес канала 2.0 — через ranking_weights RRF, не множитель к
        # Fragment.score (скор используется гейтами).
        from pdfgraph.norms import NORMS_WEIGHT, effective_norms_enabled
        if effective_norms_enabled():
            from pdfgraph.norms import norm_search_fragments
            rankings.append(norm_search_fragments(
                store, question, FUSION_CHANNEL_DEPTH))
            weights.append(NORMS_WEIGHT)
            norms_added = True
        # Ф1.32: пятый канал — подстановка алиасов (обозначение →
        # расшифровка; флаг PDFGRAPH_TERMS, по умолчанию включён — Б9).
        # Второй лексический поиск по РАСШИРЕННОМУ вопросу; сам вопрос
        # не переписывается — гейты, verify и humanize работают по
        # оригиналу. Вес канала 0.7 — через ranking_weights RRF.
        from pdfgraph.terms import TERMS_WEIGHT, effective_terms_enabled
        from pdfgraph.terms import expand_question
        if effective_terms_enabled():
            expanded = expand_question(question)
            if expanded is not None:
                rankings.append(search(store, expanded, aircraft_type,
                                       FUSION_CHANNEL_DEPTH))
                weights.append(TERMS_WEIGHT)
                terms_added = True
        # К-6: веса не должны разъезжаться с каналами — одна проверка
        # здесь дешевле, чем тихий перекос весов в rrf_fuse (он берёт
        # 1.0 для канала без веса).
        assert len(weights) == len(rankings)
    ranking_weights = None
    if norms_added or terms_added:
        # Ф1.32: веса по каналам — базовые 1.0 (лексика, вектор, чанки),
        # канал норм NORMS_WEIGHT, канал алиасов TERMS_WEIGHT; ни одного
        # канала — None (порядок прежний байт-в-байт).
        ranking_weights = weights
    fused = rrf_fuse(rankings,
                     k=effective_fusion_k(), boost=effective_exact_boost(),
                     boost_kinds=EXACT_KINDS,
                     spec_weight=effective_specificity_weight(),
                     spec_fn=spec_fn,
                     ranking_weights=ranking_weights)
    if store is not None and question is not None:
        from pdfgraph.rerank import effective_rerank_enabled, rerank_coverage
        if effective_rerank_enabled():
            lexical_keys = {(fragment.document, fragment.page)
                            for fragment in lexical}
            fused = rerank_coverage(store, question, fused, lexical_keys)
        # Ф1.19 (этап Б): свой выключатель — после этапа А, до отсечения.
        # Флаг выключен: ни одна новая строка не выполняется, поведение
        # байт-в-байт прежнее.
        from pdfgraph.crossrerank import crossrerank_enabled
        if crossrerank_enabled():
            fused = _crossrerank_head(store, question, fused)
    return fused[:limit]


def _crossrerank_head(store: Store, question: str,
                      fused: list[Fragment]) -> list[Fragment]:
    """Ф1.19: топ-``TOP_N`` слитого списка пересортировать по логитам.

    Пары строятся по полному тексту листа (:func:`Store.page_text`),
    сниппет — запас при пустом листе. Хвост за ``TOP_N`` возвращается
    как есть; ``None`` от :func:`pdfgraph.crossrerank.rerank_pairs`
    (модель недоступна) или неожиданная длина логитов — список прежний.
    """
    from pdfgraph.crossrerank import TOP_N, rerank_pairs
    head = fused[:TOP_N]
    logits = rerank_pairs(question, [store.page_text(fragment.document,
                                                     fragment.page)
                                     or fragment.snippet
                                     for fragment in head])
    if logits is None or len(logits) != len(head):
        return list(fused)
    ordered = sorted(zip(logits, head), key=lambda pair: -pair[0])
    return [fragment for _logit, fragment in ordered] + fused[TOP_N:]


def rag_search(store: Store, question: str, aircraft_type: str | None = None,
               limit: int = 10,
               settings: LLMSettings | None = None,
               search_mode: str | None = None) -> list[Fragment]:
    """Search ``question`` and its LLM paraphrases, fused with RRF.

    Code queries (``normalize_code`` non-empty) get exactly one ordinary
    ``search`` — the LLM would only add noise. Free text is expanded with
    :func:`generate_queries`; the original question and each distinct,
    non-identical variant are searched with the same ``aircraft_type`` and
    ``limit``. The fused rankings are truncated to ``limit``. When expansion
    falls back to the original question, the result equals ordinary
    ``search`` in fragments, order and scores.

    ``search_mode`` overrides the ``PDFGRAPH_SEARCH_MODE`` mode of
    :func:`pdfgraph.query.effective_search_mode`. In the hybrid modes the
    semantic channel (:func:`pdfgraph.query.vector_search`) joins as an
    extra RRF ranking whenever the mode allows it: ``hybrid_gated`` only
    when at least one lexical ranking is non-empty (the gate keeps the
    refusal invariant — no lexical hits means no model call),
    ``hybrid_full`` always, ``lexical`` never. ``rrf_fuse`` never mutates
    scores, so semantic fragments keep their ``(0.9901, 1.0]`` band.
    """
    if normalize_code(question):
        logger.debug("rag-fusion: code query %r — plain search", question)
        return search(store, question, aircraft_type, limit)
    queries = [question]
    for variant in generate_queries(question, settings=settings):
        stripped = (variant or "").strip()
        if stripped and stripped != question and stripped not in queries:
            queries.append(stripped)
    rankings = [search(store, query, aircraft_type, limit)
                for query in queries]
    mode = search_mode if search_mode is not None else effective_search_mode()
    if mode != "lexical" and (mode == "hybrid_full" or any(rankings)):
        rankings.append(vector_search(store, question, limit=limit))
    # Единая политика слияния Ф1.1: k и буст точных веток из конфига;
    # Ф1.5 — слагаемое конкретики на топ-20 слитого списка.
    return rrf_fuse(rankings, k=effective_fusion_k(),
                    boost=effective_exact_boost(),
                    boost_kinds=EXACT_KINDS,
                    spec_weight=effective_specificity_weight(),
                    spec_fn=make_specificity_fn(store,
                                                question))[:limit]


_SYNTHESIS_SYSTEM_PROMPT = (
    "Ты инженер по технической документации вертолёта Ми-8МТВ. Отвечай "
    "только на основе переданных фрагментов страниц. Не додумывай факты. "
    "Структура answer (в этом порядке, без вводных фраз):\n"
    "1) первая строка — прямой ответ на вопрос одной фразой: значение, "
    "действие или «нет подтверждений»;\n"
    "2) далее — шаги или условия списком, по одному действию на строку, "
    "если вопрос про порядок работы;\n"
    "3) в конце — ограничения, которые прямо названы в документах.\n"
    "Не пересказывай оглавление, колонтитулы, шапки и название документа. "
    "Не добавляй выводов, оценок и рекомендаций от себя. "
    "Любое число, единицу измерения и обозначение пиши ровно так, как они "
    "стоят в фрагменте: значения, которых нет в фрагментах, запрещены. "
    "Если фрагменты частично отвечают на вопрос, "
    "дай только подтверждённую часть и обозначь ограничение. "
    "Верни только JSON вида {\"answer\": str, \"citations\": "
    "[{\"document\": str, \"page\": int, \"snippet\": str}]}. "
    "В snippet копируй дословную выдержку из соответствующего фрагмента; "
    "на каждый пункт answer — своя цитата. Если ответа нет и фрагменты "
    "совсем не по теме, answer должен быть «нет подтверждений», "
    "а citations — пустым списком."
)

_ANSWERABILITY_SYSTEM_PROMPT = (
    "Ты проверяешь, есть ли в переданных фрагментах ответ на вопрос. "
    "Если фрагменты содержат частичный ответ (упоминание темы, синоним "
    "или OCR-вариант) — true. Если фрагменты совсем не по теме — false. "
    "Учитывай очевидные опечатки в вопросе, включая перестановку соседних "
    "букв и близкие OCR-варианты терминов. "
    "Если не уверен — false. Верни только JSON с полями has_answer и reason."
)

_CLASSIFICATION_SYSTEM_PROMPT = (
    "Ты определяешь, можно ли ответить на вопрос по найденным фрагментам. "
    "Верни decision=answer, если вопрос понятен и фрагменты подтверждают один "
    "смысл; decision=clarify, если запрос неясен или есть несколько "
    "правдоподобных тем с опорой на фрагменты; decision=refuse, если "
    "подходящих фрагментов нет или ты не уверен. Для clarify предложи "
    "2-3 коротких варианта и укажи fragment_ids — нулевые индексы только "
    "в переданном списке. Не придумывай документы, листы и цитаты. "
    "Верни только JSON с полями decision, reason, options. Вариант содержит "
    "id, label, fragment_ids и query_terms."
)


def _parse_synthesis_response(content: str) -> dict:
    """Parse JSON or a small marked-list fallback from the provider."""
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text,
                      flags=re.IGNORECASE).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, dict):
        answer = str(parsed.get("answer", "")).strip()
        raw_citations = parsed.get("citations", [])
        citations = []
        if isinstance(raw_citations, list):
            for item in raw_citations:
                if not isinstance(item, dict):
                    continue
                document = str(item.get("document", "")).strip()
                snippet = str(item.get("snippet", "")).strip()
                try:
                    page = int(item.get("page"))
                except (TypeError, ValueError):
                    continue
                if document and snippet:
                    citations.append({
                        "document": document,
                        "page": page,
                        "snippet": snippet,
                    })
    else:
        answer_lines: list[str] = []
        citations = []
        in_citations = False
        citation_re = re.compile(
            r"^\s*[-*•]?\s*document\s*:\s*(.*?)\s*;\s*"
            r"page\s*:\s*(\d+)\s*;\s*snippet\s*:\s*(.+?)\s*$",
            re.IGNORECASE,
        )
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.casefold() in {"citations:", "цитаты:", "источники:"}:
                in_citations = True
                continue
            if not in_citations:
                if stripped.casefold().startswith("answer:"):
                    stripped = stripped.split(":", 1)[1].strip()
                elif stripped.casefold().startswith("ответ:"):
                    stripped = stripped.split(":", 1)[1].strip()
                answer_lines.append(stripped)
                continue
            match = citation_re.match(stripped)
            if match:
                citations.append({
                    "document": match.group(1).strip(),
                    "page": int(match.group(2)),
                    "snippet": match.group(3).strip(),
                })
        answer = "\n".join(line for line in answer_lines if line).strip()

    no_evidence = answer.casefold().strip(" .!\n") == "нет подтверждений"
    if no_evidence:
        return {"answer": "", "citations": [], "refusal": True,
                "reason": "нет подтверждений в документах"}
    if not answer:
        return {"answer": "", "citations": [], "refusal": True,
                "reason": "LLM не вернул текст ответа"}
    return {"answer": answer, "citations": citations, "refusal": False,
            "reason": ""}


def _check_answerability(settings: LLMSettings, question: str,
                         fragments: list[Fragment]) -> bool:
    """Check whether the top fragments contain an answer; fail closed."""
    snippets = [
        {
            "document": fragment.document,
            "page": fragment.page,
            "snippet": fragment.snippet[:200],
        }
        for fragment in fragments[:3]
    ]
    logger.debug("answerability snippets question=%r fragments=%s", question,
                 json.dumps(snippets, ensure_ascii=False))
    response_text = ""
    try:
        contexts = [
            {
                "document": fragment.document,
                "page": fragment.page,
                "text": fragment.snippet[:1000],
            }
            for fragment in fragments[:10]
        ]
        messages = [
            {"role": "system", "content": _ANSWERABILITY_SYSTEM_PROMPT},
            {"role": "user", "content": (
                "Есть ли в этих фрагментах ответ на вопрос? Верни JSON "
                "{\"has_answer\": true/false, \"reason\": \"...\"}. "
                "Если не уверен — false.\n"
                f"Вопрос: {question}\nФрагменты:\n"
                + json.dumps(contexts, ensure_ascii=False, indent=2)
            )},
        ]
        response_text = _call_llm(settings, messages).strip()
        if response_text.startswith("```"):
            response_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", response_text,
                          flags=re.IGNORECASE).strip()
        parsed = json.loads(response_text)
        if (not isinstance(parsed, dict)
                or not isinstance(parsed.get("has_answer"), bool)
                or not isinstance(parsed.get("reason"), str)):
            logger.debug("answerability judge invalid response question=%r "
                         "response=%r", question, response_text)
            return False
        logger.debug("answerability judge question=%r has_answer=%s reason=%r",
                     question, parsed["has_answer"], parsed["reason"])
        return parsed["has_answer"]
    except Exception as exc:
        logger.debug("answerability judge failed question=%r error=%s "
                     "response=%r", question, exc, response_text)
        return False


def classify_answerability(settings: LLMSettings, question: str,
                           fragments: list[Fragment]) -> dict:
    """Classify as answer, clarify, or refuse using the top ten fragments.

    Candidate options refer to fragment indices, not model-generated
    citations. Invalid references are discarded; no valid option means a
    fail-closed refusal.
    """
    def refuse(reason: str) -> dict:
        return {"decision": "refuse", "reason": reason, "options": []}

    if not getattr(settings, "api_key", "").strip():
        return refuse("LLM недоступен: API-ключ не задан")
    if not fragments:
        return refuse("нет подтверждений в документах")

    contexts = [
        {
            "document": fragment.document,
            "page": fragment.page,
            "text": fragment.snippet[:1000],
        }
        for fragment in fragments[:10]
    ]
    messages = [
        {"role": "system", "content": _CLASSIFICATION_SYSTEM_PROMPT},
        {"role": "user", "content": (
            f"Вопрос: {question}\nФрагменты:\n"
            + json.dumps(contexts, ensure_ascii=False, indent=2)
        )},
    ]

    response_text = ""
    try:
        response_text = _call_llm(settings, messages).strip()
        if response_text.startswith("```"):
            response_text = re.sub(
                r"^```(?:json)?\s*|\s*```$", "", response_text,
                flags=re.IGNORECASE,
            ).strip()
        parsed = json.loads(response_text)
        if not isinstance(parsed, dict):
            return refuse("Некорректный ответ классификатора")

        decision = parsed.get("decision")
        reason = parsed.get("reason")
        if decision not in {"answer", "clarify", "refuse"}:
            return refuse("Некорректное решение классификатора")
        if not isinstance(reason, str):
            return refuse("Некорректный ответ классификатора")
        if decision != "clarify":
            return {"decision": decision, "reason": reason, "options": []}

        options = []
        seen_ids = set()
        raw_options = parsed.get("options")
        if not isinstance(raw_options, list):
            return refuse("Нет подтверждённых вариантов уточнения")
        for option in raw_options:
            if not isinstance(option, dict):
                continue
            option_id = option.get("id")
            label = option.get("label")
            raw_ids = option.get("fragment_ids")
            if (not isinstance(option_id, str) or not option_id.strip()
                    or option_id in seen_ids or not isinstance(label, str)
                    or not label.strip() or not isinstance(raw_ids, list)):
                continue
            fragment_ids = list(dict.fromkeys(
                fragment_id for fragment_id in raw_ids
                if type(fragment_id) is int
                and 0 <= fragment_id < len(contexts)
            ))
            if not fragment_ids:
                continue
            raw_terms = option.get("query_terms", [])
            query_terms = (
                list(dict.fromkeys(term.strip() for term in raw_terms
                                   if isinstance(term, str) and term.strip()))
                if isinstance(raw_terms, list) else []
            )
            options.append({
                "id": option_id,
                "label": label.strip(),
                "fragment_ids": fragment_ids,
                "query_terms": query_terms,
            })
            seen_ids.add(option_id)
            if len(options) == 3:
                break

        if not options:
            return refuse("Нет подтверждённых вариантов уточнения")
        return {"decision": "clarify", "reason": reason,
                "options": options}
    except Exception as exc:
        logger.debug("answerability classification failed question=%r "
                     "error=%s response=%r", question, exc, response_text)
        return refuse("нет подтверждений в документах")


def synthesize_answer(store: Store, question: str,
                      fragments: list[Fragment], settings: LLMSettings, *,
                      answerability_checked: bool = False) -> dict:
    """Synthesize an answer while sending full page text for only top 3 hits.

    All remaining retrieved fragments contribute only their search snippet.
    Returned citations are still independently checked by
    :func:`pdfgraph.verify.verify_citations` before display.
    """
    if not settings.api_key.strip():
        return {"answer": "", "citations": [], "refusal": True,
                "reason": "LLM недоступен: API-ключ не задан"}
    if not fragments:
        return {"answer": "", "citations": [], "refusal": True,
                "reason": "нет подтверждений в документах"}
    if (not answerability_checked
            and not _check_answerability(settings, question, fragments)):
        return {"answer": "", "citations": [], "refusal": True,
                "reason": "нет подтверждений в документах"}

    contexts = []
    try:
        for index, fragment in enumerate(fragments):
            if index < 3:
                source = store.page_text(fragment.document, fragment.page)[:1500]
            else:
                source = fragment.snippet[:200]
            contexts.append({
                "document": fragment.document,
                "page": fragment.page,
                "text": source,
            })
        messages = [
            {"role": "system", "content": _SYNTHESIS_SYSTEM_PROMPT},
            {"role": "user", "content": (
                f"Вопрос: {question}\nФрагменты:\n"
                + json.dumps(contexts, ensure_ascii=False, indent=2)
            )},
        ]
        response = _call_llm(settings, messages)
        logger.debug("answer synthesis response question=%r json=%s",
                     question, response)
        return _parse_synthesis_response(response)
    except Exception as exc:
        logger.debug("answer synthesis failed: %s", exc)
        if str(exc).startswith("429: Rate limit"):
            reason = "429: превышен лимит запросов. Подождите 10-30 сек."
        else:
            reason = f"LLM недоступен: {exc}"
        return {"answer": "", "citations": [], "refusal": True,
                "reason": reason}


# --- К-61: формулировка модели для веба --------------------------------------
#
# Модель (ml.km00.ru) ТОЛЬКО формулирует ответ по топ-листам выдачи —
# поиск, цитаты, отказы и уточнения остаются на правилах (решение Р2:
# модель не ищет и не судит). Любой сбой (нет ключа, таймаут, ошибка
# сервера) → None → веб показывает обычный экстрактивный ответ
# (инвариант .clinerules §1 п. 5). Ключ — только из переменной
# окружения, в код и файлы не пишется.

#: Сервер и модель по умолчанию (решение владельца 30.11.2026, вариант
#: A): по пробнику К-58 (reports/rag_probe_k58.md) deepseek дал 33/42
#: цитаты дословно за 4,1 с против 32/45 и 4,4 с у glm-5.3-flash.
WEB_MODEL_DEFAULT_URL = "https://ml.km00.ru:8443/v1"
WEB_MODEL_DEFAULT_NAME = "deepseek-v4.1-flash:1017"

#: К-69: пометка цитаты модели, не найденной дословно в тексте листа (К-28).
WEB_MODEL_UNVERIFIED = "[НЕ ПОДТВЕРЖДЕНО]"

#: К-69: причина «вывод не прошёл проверку по тексту листов» — для
#: честного уведомления в вебе (второй вид отсутствия вывода, кроме К-63).
WEB_MODEL_UNVERIFIED_VALUES = "unverified_values"

#: К-69: причина последнего отказа формулировки (пустая строка — не было
#: отказа по проверке). Сигнатура ``formulate_answer`` остаётся ``str | None``,
#: поэтому причина передаётся отдельной функцией :func:`last_rejection`.
_LAST_REJECTION: list[str] = [""]


def last_rejection() -> str:
    """К-69: причина последнего отказа формулировки (см. ``formulate_answer``)."""
    return _LAST_REJECTION[0]

_WEB_MODEL_KEY_ENV = "PDFGRAPH_WEB_MODEL_KEY"
_WEB_MODEL_URL_ENV = "PDFGRAPH_WEB_MODEL_URL"
_WEB_MODEL_NAME_ENV = "PDFGRAPH_WEB_MODEL_NAME"

#: Контекст формулировки: до 4 топ-листов × 3500 знаков (пробник К-58).
_WEB_MODEL_MAX_PAGES = 4
_WEB_MODEL_PAGE_CHARS = 3500

#: Системный промпт пробника К-58: ответ только по выдержкам, каждое
#: утверждение — с дословной цитатой в «…» и источником.
_WEB_MODEL_SYSTEM_PROMPT = (
    "Ты — инженер по технической эксплуатации вертолёта Ми-8МТВ. "
    "Отвечай на вопрос ТОЛЬКО по приведённым ниже выдержкам из документации. "
    "Дай короткий чёткий ответ по существу вопроса (2–6 предложений). "
    "Каждое ключевое утверждение подкрепляй дословной цитатой из выдержки "
    "в кавычках «...» и указывай источник в скобках: (документ, лист N). "
    "Если в выдержках ответа нет — честно напиши "
    "«В предоставленных листах ответа нет», ничего не выдумывай."
)

_WEB_QUOTE_RE = re.compile(r"«([^»]+)»|\"([^\"]{3,})\"")
_WEB_SQUASH_RE = re.compile(r"[\s\-–—]+")

#: К-63: пометка только на длинных цитатах — короткие обозначения
#: («ИН-4») машинная проверка не трогает.
_WEB_QUOTE_MIN_CHARS = 30

#: К-63: служебная фраза модели пометки не получает.
_WEB_ABSENT_PHRASE = "в предоставленных листах"


@dataclass
class WebModelSettings:
    """Настройки слоя формулировки из переменных окружения (К-61)."""

    api_key: str
    base_url: str = WEB_MODEL_DEFAULT_URL
    model: str = WEB_MODEL_DEFAULT_NAME
    temperature: float = 0.2
    max_tokens: int = 2500


def web_model_settings() -> WebModelSettings | None:
    """Настройки из окружения; без ключа слой выключен (None)."""
    key = os.environ.get(_WEB_MODEL_KEY_ENV, "").strip()
    if not key:
        return None
    return WebModelSettings(
        api_key=key,
        base_url=(os.environ.get(_WEB_MODEL_URL_ENV, "").strip()
                  or WEB_MODEL_DEFAULT_URL),
        model=(os.environ.get(_WEB_MODEL_NAME_ENV, "").strip()
               or WEB_MODEL_DEFAULT_NAME),
    )


def _web_squash(text: str) -> str:
    """Сравнение без пробелов и дефисов: OCR-перенос «сиг- нал» слипается."""
    return _WEB_SQUASH_RE.sub("", normalize_for_search(text))


def _mark_unverified_quotes(prose: str, pool_squashed: str) -> str:
    """Каждая цитата «…»/\"…\" от 30 знаков проверяется вхождением в
    текст листов; не найденная дословно получает пометку
    ``WEB_MODEL_UNVERIFIED``. Короткие цитаты-обозначения и служебная
    фраза «В предоставленных листах ответа нет» пометки не получают
    (К-63)."""
    parts: list[str] = []
    last = 0
    marked = False
    for match in _WEB_QUOTE_RE.finditer(prose):
        quote = (match.group(1) or match.group(2) or "").strip()
        if len(quote) < _WEB_QUOTE_MIN_CHARS \
                or _WEB_ABSENT_PHRASE in normalize_for_search(quote) \
                or _web_squash(quote) in pool_squashed:
            continue
        parts.append(prose[last:match.end()])
        parts.append(f" {WEB_MODEL_UNVERIFIED}")
        last = match.end()
        marked = True
    if not marked:
        return prose
    parts.append(prose[last:])
    return "".join(parts)


def formulate_answer(store: Store, question: str,
                     fragments: list[Fragment],
                     settings: WebModelSettings | None = None) -> str | None:
    """Формулировка модели по топ-листам выдачи; None при любом сбое.

    Цитаты в тексте машинно проверены по ``pages.text`` (нормализованное
    вхождение со склейкой OCR-переносов); неподтверждённые помечены
    ``WEB_MODEL_UNVERIFIED``. Модель не ищет и не судит: отказ и
    уточнение сюда не приходят (их решают правила).
    """
    if settings is None:
        settings = web_model_settings()
    # К-69: причина отказа относится к одному вызову — сбрасываем её,
    # иначе веб прочтёт причину прошлого вопроса.
    _LAST_REJECTION[0] = ""
    if settings is None or not fragments:
        return None
    pages: list[dict] = []
    seen: set[tuple[str, int]] = set()
    # К74: лист-обрывок в пул модели не идёт — на разрушенных колонках она
    # формулирует по мусору. Модель не зовётся, если содержательных листов
    # не осталось: правила решают, ответ выдаётся цитатами.
    from pdfgraph.answer import is_shredded_page

    for fragment in fragments:
        key = (fragment.document, fragment.page)
        if key in seen:
            continue
        seen.add(key)
        text = store.page_text(fragment.document, fragment.page)
        if not text.strip():
            continue
        if is_shredded_page(text):
            logger.debug("К74: лист-обрывок не в пуле модели %s:%s",
                         fragment.document, fragment.page)
            continue
        pages.append({"document": fragment.document,
                      "page": fragment.page,
                      "text": text[:_WEB_MODEL_PAGE_CHARS]})
        if len(pages) >= _WEB_MODEL_MAX_PAGES:
            break
    if not pages:
        return None
    excerpts = "\n\n".join(
        f"--- Выдержка {i + 1}: {p['document']}, лист {p['page']} ---\n"
        f"{p['text']}" for i, p in enumerate(pages))
    messages = [
        {"role": "system", "content": _WEB_MODEL_SYSTEM_PROMPT},
        {"role": "user",
         "content": f"Вопрос: {question}\n\nВыдержки из документации:\n"
                    f"{excerpts}"},
    ]
    try:
        prose = _call_llm(settings, messages).strip()
    except Exception as exc:
        logger.debug("К-61: формулировка не удалась question=%r error=%s",
                     question, exc)
        return None
    if not prose:
        return None
    pool = _web_squash("\n".join(p["text"] for p in pages))
    # К-69 (инвариант §1 п.8): числа, единицы и обозначения вывода сверяются
    # с текстом листов пула; не подтвердилось хоть одно — вывода нет, веб
    # показывает обычный ответ по правилам с честным уведомлением.
    from pdfgraph.verify import find_unverified_values

    # Номера листов пула добавляются к тексту: ссылка «лист 47» в выводе —
    # указатель на проверенный лист, а не выдуманное значение (К-61).
    unverified = find_unverified_values(
        prose,
        [p["text"] for p in pages] + [str(p["page"]) for p in pages])
    if unverified:
        logger.warning(
            "К-69: вывод не прошёл проверку по листам question=%r values=%s",
            question, ", ".join(unverified))
        # Контракт ``formulate_answer`` — ``str | None``; причина отказа
        # для уведомления веба пишется в лог и в журнал последней
        # формулировки (``last_rejection``).
        _LAST_REJECTION[0] = WEB_MODEL_UNVERIFIED_VALUES
        return None
    _LAST_REJECTION[0] = ""
    return _mark_unverified_quotes(prose, pool)
