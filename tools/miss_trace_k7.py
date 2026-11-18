# -*- coding: utf-8 -*-
"""К-7: диагностика промахов hit@5 — где теряется нужный лист (только замер).

Код продукта не меняется. Для каждого промаха hit@5 замер отвечает на
один вопрос: на каком шаге пропал ожидаемый лист.

Шаги (умолчания окружения, та же цепочка, что видит метрика):

- Ш1 — лист есть в ``pages`` и есть ли на нём слова вопроса; тело индекса
  строится как в ``reindex-text``: ``normalize_for_search(clean_search_text)``;
- Ш2 — лексический канал ``search``: позиция листа в пуле (топ-10, как
  ``pdfgraph/answer.py:1131–1132``) и на глубине 1000;
- Ш3 — векторный канал ``vector_search`` с ``aircraft_type`` (как
  ``answer.py:1141–1143``): позиция в пуле 50 и на глубине 1000;
- Ш4 — слияние ``fuse_hybrid`` при штатных глубинах (лексика 10, вектор 50);
- Ш5 — ``build_answer``: топ-5 и причина отказа (гейты поверх выдачи).

Запуск: ``venv\\Scripts\\python.exe tools\\miss_trace_k7.py``
База читается на КОПИИ (tempdir), рабочая ``graph.db`` не открывается.
Отчёт: ``reports/miss_trace_k7.md`` (дублируется в stdout).

Модель не вызывается: ``build_answer`` без синтеза и без расширения
запроса, поэтому отчёт воспроизводим без сети.
"""

from __future__ import annotations

import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pdfgraph.answer import build_answer  # noqa: E402
from pdfgraph.query import (  # noqa: E402
    effective_search_mode,
    search,
    vector_search,
)
from pdfgraph.rag_fusion import (  # noqa: E402
    FUSION_CHANNEL_DEPTH,
    fuse_hybrid,
    make_specificity_fn,
)
from pdfgraph.store import Store  # noqa: E402
from pdfgraph.textclean import clean_search_text  # noqa: E402
from pdfprepare.normalize import normalize_for_search  # noqa: E402

#: Глубина диагностики: «лист вообще есть в канале или нет».
DEEP = 1000
#: Штатный размер выдачи до гейтов (``answer.py:1132``).
PROD_DEPTH = 10
#: Размер пула выдачи, из которого метрика смотрит топ-5.
TOP_N = 5

CLASS_ABSENT = "лист отсутствует в базе"
CLASS_NOWORDS = "слов вопроса нет на листе (OCR/синонимы)"
CLASS_NOCHANNEL = "каналы не нашли даже на глубине 1000"
CLASS_DEEP = "нашёл только глубже пула (51–1000)"
CLASS_FUSION = "пул нашёл, слияние/отсечка ниже топ-5"
CLASS_GATE = "был в топ-5, дальше гейт/фильтр"
CLASS_OK = "в топ-5 (расхождение с прогоном)"
CLASS_ORDER = (CLASS_ABSENT, CLASS_NOWORDS, CLASS_NOCHANNEL, CLASS_DEEP,
               CLASS_FUSION, CLASS_GATE, CLASS_OK)


def _index_body(text: str) -> str:
    """Тело поискового индекса листа — как в ``reindex-text``."""
    return normalize_for_search(clean_search_text(text))


def _page_exists(store: Store, document: str, page: int) -> bool:
    """Есть ли строка листа в ``pages`` (пустой текст — тоже лист)."""
    row = store._connection.execute(  # чтение строки, как в answer._page_codes
        "SELECT 1 FROM pages WHERE document = ? AND page = ?",
        (document, page)).fetchone()
    return row is not None


def _keys(fragments) -> list[tuple[str, int]]:
    """Пары (документ, лист) в порядке выдачи."""
    return [(fragment.document, fragment.page) for fragment in fragments]


def _best_pos(keys: list[tuple[str, int]],
              refs: list[tuple[str, int]]) -> int | None:
    """Лучшая (минимальная) 1-based позиция любого ожидаемого листа."""
    found = []
    for ref in refs:
        try:
            found.append(keys.index(ref) + 1)
        except ValueError:
            continue
    return min(found) if found else None


def _coverage(question: str, body: str) -> tuple[int, int, list[str]]:
    """(слов вопроса на листе, всего слов, первые отсутствующие)."""
    tokens = [token for token in normalize_for_search(question).split() if token]
    missing = [token for token in tokens if token not in body]
    return len(tokens) - len(missing), len(tokens), missing[:6]


@dataclass
class Chain:
    """Выход каналов при разных глубинах."""

    lex_deep: list = field(default_factory=list)
    vec_deep: list = field(default_factory=list)
    fused: list = field(default_factory=list)


def _chain(store: Store, question: str,
           aircraft_type: str | None) -> Chain:
    """Повторить цепочку ``build_answer`` без гейтов, но на глубине 1000."""
    lex_deep = search(store, question, aircraft_type, DEEP)
    vec_deep = vector_search(store, question, limit=DEEP,
                             aircraft_type=aircraft_type)
    lex_top = lex_deep[:PROD_DEPTH]
    mode = effective_search_mode()
    if lex_top and mode != "lexical":
        fused = fuse_hybrid(lex_top, vec_deep[:FUSION_CHANNEL_DEPTH],
                            limit=PROD_DEPTH,
                            spec_fn=make_specificity_fn(store, question),
                            store=store, question=question,
                            aircraft_type=aircraft_type)
    else:
        fused = list(lex_top)
    return Chain(lex_deep=lex_deep, vec_deep=vec_deep, fused=fused)

@dataclass
class Trace:
    """Замер одного промаха: где лист был и где пропал."""

    qid: str
    question: str
    refs: list[tuple[str, int]]
    pages_present: int
    words_present: int
    words_total: int
    words_missing: list[str]
    lex_pool: int | None
    lex_deep: int | None
    vec_pool: int | None
    vec_deep: int | None
    fused_pos: int | None
    final_pos: int | None
    refusal: bool
    reason: str
    final_top: list[tuple[str, int]]
    klass: str


def _classify(trace: Trace) -> str:
    """Класс причины по порядку воронки (первый, где лист пропал)."""
    if trace.pages_present == 0:
        return CLASS_ABSENT
    if trace.final_pos is not None:
        return CLASS_OK
    if trace.fused_pos is not None and trace.fused_pos <= TOP_N:
        return CLASS_GATE
    if trace.fused_pos is not None:
        return CLASS_FUSION
    if trace.lex_pool is not None or trace.vec_pool is not None:
        return CLASS_FUSION
    if trace.lex_deep is not None or trace.vec_deep is not None:
        return CLASS_DEEP
    if trace.words_total and trace.words_present == 0:
        return CLASS_NOWORDS
    return CLASS_NOCHANNEL


def _behavior(question) -> str:
    """Поведение записи, как в ``tests/golden/metrics.py:473–476``."""
    if question.expected_behavior:
        return question.expected_behavior
    return "answer" if question.expected_pages else "refuse"


def _answerable(question) -> bool:
    """Вопросы из знаменателя hit@5 — как в ``metrics.py:482–484``."""
    return (question.status == "ready"
            and _behavior(question) in ("answer", "partial")
            and bool(question.expected_pages or question.acceptable))


def _hit(store: Store, question) -> bool:
    """Попадание в топ-5 по правилу ``metrics.py:422–423``."""
    answer = build_answer(store, question.question, question.aircraft_type)
    refs = {(ref.doc, ref.page) for ref in question.answer_refs}
    return any((fragment.document, fragment.page) in refs
               for fragment in answer.fragments[:TOP_N])


def _trace_one(store: Store, question) -> Trace:
    """Полный замер одного вопроса по воронке Ш1–Ш5."""
    refs = [(ref.doc, ref.page) for ref in question.answer_refs]
    present = [ref for ref in refs if _page_exists(store, ref[0], ref[1])]
    words_present = words_total = 0
    words_missing: list[str] = []
    if present:
        body = _index_body(store.page_text(present[0][0], present[0][1]))
        words_present, words_total, words_missing = _coverage(
            question.question, body)
    chain = _chain(store, question.question, question.aircraft_type)
    answer = build_answer(store, question.question, question.aircraft_type)
    # Метрика смотрит только топ-5 ответа (metrics.py:422–423), не весь список.
    final_keys = _keys(answer.fragments[:TOP_N])
    trace = Trace(
        qid=question.id, question=question.question, refs=refs,
        pages_present=len(present),
        words_present=words_present, words_total=words_total,
        words_missing=words_missing,
        lex_pool=_best_pos(_keys(chain.lex_deep[:PROD_DEPTH]), refs),
        lex_deep=_best_pos(_keys(chain.lex_deep), refs),
        vec_pool=_best_pos(_keys(chain.vec_deep[:FUSION_CHANNEL_DEPTH]), refs),
        vec_deep=_best_pos(_keys(chain.vec_deep), refs),
        fused_pos=_best_pos(_keys(chain.fused), refs),
        final_pos=_best_pos(final_keys, refs),
        refusal=bool(answer.refusal), reason=answer.reason or "",
        final_top=final_keys[:TOP_N],
        klass="",
    )
    trace.klass = _classify(trace)
    return trace

_MEANING = {
    CLASS_ABSENT: ("Ожидаемого листа нет в базе: другая редакция книги или иная "
                   "нумерация. Лечение — данные, не поиск."),
    CLASS_NOWORDS: ("Слов вопроса нет на листе в индексируемом виде (OCR, "
                    "синонимы). Лечение — синонимы или OCR, не веса."),
    CLASS_NOCHANNEL: ("Ни лексика, ни вектор не нашли лист даже на глубине "
                      "1000: вопрос и лист говорят разными словами."),
    CLASS_DEEP: ("Лист найден, но глубже пула 50: канал работает, вопрос — "
                 "шире пул или вес, а не переписывание поиска."),
    CLASS_FUSION: ("Лист был в пуле каналов, слияние или отсечка опустили его "
                   "ниже топ-5: конкуренция документов."),
    CLASS_GATE: ("Лист был в топ-5 до гейтов и не попал в ответ: выбросил "
                 "гейт или фильтр, причина — в строке «причина отказа»."),
    CLASS_OK: ("Лист в топ-5 при повторном замере: расхождение с последним "
               "прогоном, проверить окружение и версию базы."),
}


def _pos(value: int | None) -> str:
    """Позиция в списке или «нет»."""
    return "нет" if value is None else str(value)


def _render_intro(misses: int, answerable: int, seconds: float) -> list[str]:
    """Шапка отчёта: что и на чём замерено."""
    stamp = datetime.now().strftime("%d.%m.%Y %H:%M")
    return [
        "# К-7. Диагностика промахов hit@5", "",
        f"Замер {stamp}: копия базы, только чтение, модель не вызывается.",
        f"Вопросов в знаменателе hit@5: {answerable}; промахов: {misses}; "
        f"время замера: {seconds:.0f} с.",
        "Воронка: Ш1 лист и слова вопроса → Ш2 лексика (пул 10 / глубина "
        "1000) → Ш3 вектор (пул 50 / глубина 1000) → Ш4 слияние топ-10 → "
        "Ш5 ответ топ-5 и гейты.", "",
    ]


def _render_summary(traces: list["Trace"]) -> list[str]:
    """Сводка по классам причин."""
    counts = Counter(trace.klass for trace in traces)
    lines = ["## Итог", "", "| класс | вопросов | id |", "|---|---|---|"]
    for klass in CLASS_ORDER:
        ids = [trace.qid for trace in traces if trace.klass == klass]
        if ids:
            lines.append(f"| {klass} | {len(ids)} | {', '.join(ids)} |")
    lines.append("")
    return lines


def _render_meaning(traces: list["Trace"]) -> list[str]:
    """Что означает каждый встреченный класс."""
    counts = Counter(trace.klass for trace in traces)
    lines = ["## Что это значит", ""]
    for klass in CLASS_ORDER:
        if counts[klass]:
            lines.append(f"- **{klass}** ({counts[klass]}): {_MEANING[klass]}")
    lines.append("")
    return lines


def _short(document: str) -> str:
    """Короткое имя документа для строки топ-5."""
    return document if len(document) <= 26 else document[:25] + "…"


def _render_one(trace: "Trace") -> list[str]:
    """Блок одного промаха: таблица шагов и класс."""
    refs = "; ".join(f"{doc}, лист {page}" for doc, page in trace.refs)
    top = "; ".join(f"{_short(doc)} л.{page}"
                    for doc, page in trace.final_top) or "пусто"
    words = f"{trace.words_present} из {trace.words_total}"
    if trace.words_missing:
        words += f"; нет: {', '.join(trace.words_missing)}"
    state = "отказ" if trace.refusal else "ответ"
    lines = [f"### {trace.qid} — «{trace.question}»", "",
             "| шаг | результат |", "|---|---|",
             f"| ожидаемый лист | {refs or 'нет ожиданий'} |",
             f"| Ш1 лист в базе | {trace.pages_present} из {len(trace.refs)} |",
             f"| Ш1 слова вопроса на листе | {words} |",
             f"| Ш2 лексика: пул 10 / глубина 1000 | "
             f"{_pos(trace.lex_pool)} / {_pos(trace.lex_deep)} |",
             f"| Ш3 вектор: пул 50 / глубина 1000 | "
             f"{_pos(trace.vec_pool)} / {_pos(trace.vec_deep)} |",
             f"| Ш4 слияние топ-10 | {_pos(trace.fused_pos)} |",
             f"| Ш5 {state}, позиция листа в топ-5 | "
             f"{_pos(trace.final_pos)} |"]
    if trace.reason:
        lines.append(f"| причина отказа | {trace.reason} |")
    lines += [f"| топ-5 ответа | {top} |",
              f"| **класс** | **{trace.klass}** |", ""]
    return lines


def main() -> int:
    """Прогнать воронку по всем промахам и записать отчёт."""
    from tests.golden.metrics import copy_store, load_questions

    started = time.perf_counter()
    answerable = [item for item in load_questions() if _answerable(item)]
    traces: list[Trace] = []
    with tempfile.TemporaryDirectory(prefix="k7_miss_trace_") as tmp:
        copy_path = Path(tmp) / "graph.db"
        copy_store(REPO_ROOT / "graph.db", copy_path)
        store = Store(str(copy_path))
        try:
            missed = [item for item in answerable if not _hit(store, item)]
            for item in missed:
                trace = _trace_one(store, item)
                traces.append(trace)
                print(f"{trace.qid}: {trace.klass}", flush=True)
        finally:
            store.close()
    seconds = time.perf_counter() - started
    lines = _render_intro(len(traces), len(answerable), seconds)
    lines += _render_summary(traces)
    lines += _render_meaning(traces)
    lines += ["## По вопросам", ""]
    for trace in traces:
        lines += _render_one(trace)
    report = "\n".join(lines) + "\n"
    out = REPO_ROOT / "reports" / "miss_trace_k7.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    print(f"\nОтчёт: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

