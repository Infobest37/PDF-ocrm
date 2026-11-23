"""Золотой набор и автотест метрик — карточка 0.1 (Фаза 0).

Роль файла: загрузчик вопросов, прогон через цепочку CLI ``ask`` без
старта процесса, расчёт метрик, таблица и отчёт ``reports/golden_run.json``.

Формат вопросов — TOML (``tests/golden/questions.toml``), читается
стандартным :mod:`tomllib`; pyyaml не добавляется — формат изменён
с YAML на TOML по согласованию владельца.

Прогон: ``Store`` на КОПИИ ``graph.db`` (рабочая БД не открывается на
запись, правка 4) → один холостой прогрев-запрос вне учёта (правка 3) →
для каждого вопроса ``build_answer(store, question, aircraft_type)`` →
``verify_citations`` → ``all_verified``; замер ``time.perf_counter``
охватывает только поиск + ответ + верификацию цитат.

Метрики — по каждому mode отдельно и по итогу (``summary``), с n
(правка 2), при пустом знаменателе value=None (JSON null, в таблице
«n/a», правка 1):
- ``hit_at_5`` — доля ready-вопросов с ожидаемыми листами, у которых
  хотя бы один ожидаемый лист входит в топ-5 фрагментов;
- ``doc_hit_at_5`` — то же, но без привязки к листу: ожидаемый
  документ (любой его лист) входит в топ-5 — индикатор №2 (Ф1.1,
  помогает отделять промахи ранжирования от сдвига нумерации изданий);
- ``citation_precision`` — ok-цитаты / все проверенные цитаты
  ready-вопросов;
- ``refusal_recall`` — корректно отклонённые внекорпусные / все
  внекорпусные (готовые вопросы с пустыми ожиданиями);
- ``refusal_false_on_found`` — отказ при правильном листе в топ-5 /
  все найденные; ложный отказ, требование 0.00 (Ф1.3б.1 — деление,
  как на полигоне ``tools/gates_polygon_f13b.py``);
- ``refusal_on_miss`` — отказ на промахе (правильного листа в топ-5
  не было — отказ обязателен) / все промахи; доля выполненных;
- ``refusal_false`` — сводный по корпусным (смесь найденных и
  промахов); для контроля ложных отказов использовать
  ``refusal_false_on_found`` (Ф1.3б.1);
- ``latency_median_ms`` — медиана (build_answer + verify) по
  ready-вопросам; старт процесса и открытие БД не входят.

Необязательные поля записи (К-4г; старые записи не ломаются):
- ``acceptable`` — список пар ``{doc, "pages.page"}``: допустимые листы
  ответа; попадание (``hit_at_5``, ``doc_hit_at_5``,
  ``hit_at_5_with_neighbors``) — любой допустимый лист в топ-5. Для
  новых записей ``expected_doc``/``expected_pages`` выводятся из
  ``acceptable``; у старых остаются как были;
- ``key_facts`` — дословные значения, подтверждённые на листе
  (справочное поле, в метрики Фазы 0 не входит);
- ``expected_behavior`` — ``answer`` | ``partial`` | ``clarify`` |
  ``refuse``; запись с ``clarify`` не попадает ни в ``hit_at_5``, ни в
  refusal-метрики (уточнение — не отказ);
- ``verified_by``, ``verified_at``, ``source_note`` — кто, когда и на
  основании чего подтвердил ожидание.

Статус ``superseded`` (К-4г): запись остаётся в наборе и печатается
отдельным блоком, но в метрики не входит; требует ``source_note``.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import pathname2url

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_STORE_PATH = REPO_ROOT / "graph.db"
DEFAULT_QUESTIONS_PATH = REPO_ROOT / "tests" / "golden" / "questions.toml"
DEFAULT_REPORT_PATH = REPO_ROOT / "reports" / "golden_run.json"

try:
    from pdfgraph.answer import Answer, build_answer
    from pdfgraph.store import Store
    from pdfgraph.verify import CitationCheck, all_verified, verify_citations
except ModuleNotFoundError:  # запуск как скрипт вне pytest
    sys.path.insert(0, str(REPO_ROOT))
    from pdfgraph.answer import Answer, build_answer
    from pdfgraph.store import Store
    from pdfgraph.verify import CitationCheck, all_verified, verify_citations

MODES: tuple[str, ...] = ("explain", "fault", "procedure")
STATUSES: tuple[str, ...] = ("todo", "ready", "superseded")
#: Ожидаемое поведение записи (К-4г); пустая строка — старый набор.
BEHAVIORS: tuple[str, ...] = ("answer", "partial", "clarify", "refuse")
REQUIRED_FIELDS: tuple[str, ...] = (
    "id", "mode", "status", "question", "aircraft_type", "ata",
    "expected_doc", "expected_pages", "notes",
)
#: Необязательные поля (К-4г): старые записи читаются без них.
OPTIONAL_FIELDS: tuple[str, ...] = (
    "acceptable", "key_facts", "expected_behavior",
    "verified_by", "verified_at", "source_note",
)
#: Холостой прогрев-запрос перед замером; в метрики не попадает.
WARMUP_QUESTION = "несущий винт"


@dataclass(frozen=True)
class AcceptableRef:
    """Допустимая пара (документ, лист) из поля ``acceptable`` (К-4г)."""

    doc: str
    page: int


@dataclass(frozen=True)
class GoldenQuestion:
    """Одна запись золотого набора: обязательные поля + необязательные.

    Необязательные поля (К-4г) имеют умолчания, поэтому старые записи
    конструируются и читаются без изменений; ``superseded``-записи
    загружаются, но в метрики не входят.
    """

    id: str
    mode: str
    status: str
    question: str
    aircraft_type: str
    ata: str
    expected_doc: str
    expected_pages: tuple[int, ...]
    notes: str
    acceptable: tuple[AcceptableRef, ...] = ()
    key_facts: tuple[str, ...] = ()
    expected_behavior: str = ""
    verified_by: str = ""
    verified_at: str = ""
    source_note: str = ""

    @property
    def in_metrics(self) -> bool:
        """todo и superseded не считаются в метриках (0.1 + К-4г)."""
        return self.status == "ready"

    @property
    def is_superseded(self) -> bool:
        """Запись заменена другой и считается только справочно (К-4г)."""
        return self.status == "superseded"

    @property
    def answer_refs(self) -> tuple[AcceptableRef, ...]:
        """Допустимые пары (документ, лист): ``acceptable``, иначе старые поля.

        Для старых записей ``acceptable`` пуст — пары строятся из
        ``expected_doc``/``expected_pages``, поведение метрик не меняется.
        """
        if self.acceptable:
            return self.acceptable
        if self.expected_doc and self.expected_pages:
            return tuple(AcceptableRef(doc=self.expected_doc, page=page)
                         for page in self.expected_pages)
        return ()

    @property
    def expect_answer(self) -> bool:
        """Должен получить ответ: answer/partial либо старые листы."""
        if not self.in_metrics:
            return False
        if self.expected_behavior:
            return self.expected_behavior in ("answer", "partial")
        return bool(self.expected_pages) or bool(self.acceptable)

    @property
    def expect_refusal(self) -> bool:
        """Должен отказать: refuse либо старые пустые ожидания."""
        if not self.in_metrics:
            return False
        if self.expected_behavior:
            return self.expected_behavior == "refuse"
        return not self.expected_pages and not self.acceptable


def _refs_from_item(item: dict) -> tuple[AcceptableRef, ...]:
    """Собрать ``acceptable`` записи в кортеж пар (К-4г)."""
    return tuple(AcceptableRef(doc=ref["doc"], page=ref["pages.page"])
                 for ref in item.get("acceptable", ()))


def _derive_expectations(refs: tuple[AcceptableRef, ...]
                         ) -> tuple[str, tuple[int, ...]]:
    """Вывести ``expected_doc``/``expected_pages`` из ``acceptable``.

    Один документ — он же ``expected_doc``; разные документы — пустая
    строка (ожидание задано парами, печать возьмёт ``acceptable``).
    """
    docs = {ref.doc for ref in refs}
    pages = tuple(sorted({ref.page for ref in refs}))
    return (docs.pop() if len(docs) == 1 else ""), pages


def load_questions(path: str | Path = DEFAULT_QUESTIONS_PATH
                   ) -> list[GoldenQuestion]:
    """Прочитать набор и проверить схему: поля, статусы, дубли id.

    Готовому вопросу нужны ожидания: непустой ``expected_pages``,
    непустой ``acceptable`` (К-4г) либо пустые ожидания без поведения
    answer/partial (вне корпуса — «должен отказать»). У новых записей
    ``expected_doc``/``expected_pages`` выводятся из ``acceptable``.
    """
    src = Path(path)
    if not src.is_file():
        raise FileNotFoundError(f"нет файла золотого набора: {src}")
    with open(src, "rb") as handle:
        data = tomllib.load(handle)
    items = data.get("question")
    if not isinstance(items, list) or not items:
        raise ValueError(f"{src}: нет массива записей [[question]]")
    questions: list[GoldenQuestion] = []
    seen: dict[str, int] = {}
    for index, item in enumerate(items, start=1):
        _validate_item(src, index, item, seen)
        seen[item["id"]] = index
        acceptable = _refs_from_item(item)
        expected_doc = item["expected_doc"]
        expected_pages = tuple(item["expected_pages"])
        if acceptable and not expected_pages:
            expected_doc, expected_pages = _derive_expectations(acceptable)
        questions.append(GoldenQuestion(
            id=item["id"], mode=item["mode"], status=item["status"],
            question=item["question"], aircraft_type=item["aircraft_type"],
            ata=item["ata"], expected_doc=expected_doc,
            expected_pages=expected_pages, notes=item["notes"],
            acceptable=acceptable,
            key_facts=tuple(item.get("key_facts", ())),
            expected_behavior=item.get("expected_behavior", ""),
            verified_by=item.get("verified_by", ""),
            verified_at=item.get("verified_at", ""),
            source_note=item.get("source_note", "")))
    return questions


def _validate_item(src: Path, index: int, item: object,
                   seen: dict[str, int]) -> None:
    """Проверить одну запись: обязательные поля, типы, дубли id."""
    if not isinstance(item, dict):
        raise ValueError(f"{src}: запись #{index} не является таблицей")
    missing = [f for f in REQUIRED_FIELDS if f not in item]
    if missing:
        raise ValueError(f"{src}: запись #{index}: нет обязательных полей: "
                         f"{', '.join(missing)}")
    unknown = [f for f in item if f not in REQUIRED_FIELDS + OPTIONAL_FIELDS]
    if unknown:
        raise ValueError(f"{src}: запись #{index}: неожиданные поля: "
                         f"{', '.join(unknown)}")
    qid = item["id"]
    if not isinstance(qid, str) or not qid.strip():
        raise ValueError(f"{src}: запись #{index}: id — непустая строка")
    if qid in seen:
        raise ValueError(f"{src}: дубль id {qid!r}: записи #{seen[qid]} "
                         f"и #{index}")
    if item["mode"] not in MODES:
        raise ValueError(f"{src}: запись #{index} (id {qid!r}): "
                         f"mode={item['mode']!r}, ожидался один из {MODES}")
    if item["status"] not in STATUSES:
        raise ValueError(f"{src}: запись #{index} (id {qid!r}): "
                         f"status={item['status']!r}, ожидался один из "
                         f"{STATUSES}")
    for field in ("question", "aircraft_type"):
        if not isinstance(item[field], str) or not item[field].strip():
            raise ValueError(f"{src}: запись #{index} (id {qid!r}): поле "
                             f"{field!r} — непустая строка")
    for field in ("ata", "expected_doc", "notes"):
        if not isinstance(item[field], str):
            raise ValueError(f"{src}: запись #{index} (id {qid!r}): поле "
                             f"{field!r} — строка")
    pages = item["expected_pages"]
    if not isinstance(pages, list) or any(
            isinstance(p, bool) or not isinstance(p, int) for p in pages):
        raise ValueError(f"{src}: запись #{index} (id {qid!r}): "
                         "expected_pages — список целых листов")
    if item["status"] == "ready" and not pages and item["expected_doc"] \
            and not item.get("acceptable"):
        raise ValueError(f"{src}: запись #{index} (id {qid!r}): ready без "
                         "expected_pages — это внекорпусный вопрос; тогда "
                         "и expected_doc должен быть пустым")
    _validate_optional(src, index, qid, item)


def _validate_optional(src: Path, index: int, qid: str, item: dict) -> None:
    """Проверить необязательные поля записи (К-4г).

    ``acceptable`` — список пар ``{doc, "pages.page"}``; ``key_facts`` —
    список непустых строк; ``expected_behavior`` — из :data:`BEHAVIORS`;
    ``superseded`` обязана объяснить замену в ``source_note``.
    """
    where = f"{src}: запись #{index} (id {qid!r})"
    refs = item.get("acceptable")
    if refs is not None:
        if not isinstance(refs, list):
            raise ValueError(f"{where}: acceptable — список пар "
                             "{doc, \"pages.page\"}")
        for ref in refs:
            if not isinstance(ref, dict):
                raise ValueError(f"{where}: acceptable — элемент не таблица")
            keys = set(ref) - {"doc", "pages.page"}
            if keys or "doc" not in ref or "pages.page" not in ref:
                raise ValueError(f"{where}: acceptable — у пары лишние/"
                                 f"недостающие ключи: {sorted(keys)}")
            if not isinstance(ref["doc"], str) or not ref["doc"].strip():
                raise ValueError(f"{where}: acceptable.doc — непустая строка")
            page = ref["pages.page"]
            if isinstance(page, bool) or not isinstance(page, int) or page < 0:
                raise ValueError(f"{where}: acceptable.\"pages.page\" — "
                                 "целый лист")
    facts = item.get("key_facts", [])
    if not isinstance(facts, list) or any(
            not isinstance(fact, str) or not fact.strip() for fact in facts):
        raise ValueError(f"{where}: key_facts — список непустых строк")
    behavior = item.get("expected_behavior", "")
    if not isinstance(behavior, str):
        raise ValueError(f"{where}: expected_behavior — строка")
    if behavior and behavior not in BEHAVIORS:
        raise ValueError(f"{where}: expected_behavior={behavior!r}, "
                         f"ожидался один из {BEHAVIORS}")
    for field in ("verified_by", "verified_at", "source_note"):
        if field in item and not isinstance(item[field], str):
            raise ValueError(f"{where}: поле {field!r} — строка")
    if item["status"] == "superseded" and \
            not item.get("source_note", "").strip():
        raise ValueError(f"{where}: superseded без source_note — "
                         "не объяснена замена")


def copy_store(source: str | Path, target: str | Path) -> None:
    """Скопировать рабочую БД в темп-каталог, не записывая в неё.

    Основной путь — sqlite ``backup()`` поверх read-only подключения;
    если это невозможно — файловая копия db + ``-wal`` + ``-shm``.
    """
    source, target = Path(source), Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        uri = f"file:{pathname2url(str(source))}?mode=ro"
        src = sqlite3.connect(uri, uri=True)
        try:
            dst = sqlite3.connect(str(target))
            try:
                src.backup(dst)
                return
            finally:
                dst.close()
        finally:
            src.close()
    except sqlite3.Error:
        pass
    for suffix in ("", "-wal", "-shm"):
        part = source.with_name(source.name + suffix)
        if part.is_file():
            shutil.copy2(part, target.with_name(target.name + suffix))


def run_all(store_path: str | Path, questions: list[GoldenQuestion],
            warmup_question: str = WARMUP_QUESTION) -> tuple[list[dict], dict]:
    """Прогнать вопросы через цепочку ``ask`` на копии БД.

    Один холостой прогрев-запрос выполняется до замера и не попадает
    ни в строки, ни в метрики (правка 3). Возвращает (rows, meta).
    """
    store = Store(str(store_path))
    try:
        stats_before = store.stats()
        build_answer(store, warmup_question, None)  # холостой прогрев
        rows: list[dict] = []
        for question in questions:
            started = time.perf_counter()
            answer = build_answer(store, question.question,
                                  question.aircraft_type)
            checks = verify_citations(answer, store)
            latency_ms = (time.perf_counter() - started) * 1000.0
            rows.append(_row_for(question, answer, checks, latency_ms))
        stats_after = store.stats()
        meta = {
            "store_path": str(store_path),
            "warmup_question": warmup_question,
            "warmup_excluded": True,
            "stats_before": stats_before,
            "stats_after": stats_after,
            "stats_equal": stats_before == stats_after,
            "latency_note": ("в замер входит только поиск + ответ + "
                             "верификация; старт процесса и открытие БД "
                             "не входят"),
        }
        return rows, meta
    finally:
        store.close()


def _row_for(question: GoldenQuestion, answer: Answer,
             checks: list[CitationCheck], latency_ms: float) -> dict:
    """Собрать строку отчёта по одному вопросу.

    Нумерация листов — индексация графа (столбец pages.page): та же,
    какую печатает CLI ``ask`` и записывают в ``docs/tests_manual.md``.
    ``hit`` — только для готовых вопросов с ожиданиями: хотя бы одна
    допустимая пара (документ, лист) из ``acceptable`` в топ-5 (К-4г:
    пар может быть несколько и в разных документах); у старых записей
    пары строятся из ``expected_doc``/``expected_pages``. Для todo и
    superseded — ``None`` (в метриках не участвуют).
    """
    top5 = [
        {"document": fragment.document, "page": fragment.page,
         "score": round(fragment.score, 4), "kind": fragment.kind}
        for fragment in answer.fragments[:5]
    ]
    citations = [
        {"document": check.document, "page": check.page,
         "ok": bool(check.ok), "reason": check.reason}
        for check in checks
    ]
    refusal = bool(answer.refusal)
    refs = question.answer_refs
    hit = None
    doc_hit = None
    if question.expect_answer:
        hit = any(fragment.document == ref.doc and fragment.page == ref.page
                  for fragment in answer.fragments[:5] for ref in refs)
        doc_hit = any(fragment.document == ref.doc
                      for fragment in answer.fragments[:5] for ref in refs)
    # Ф1.7: окно соседних листов — отдельная метрика, hit_at_5 не меняет:
    # попадание — любая допустимая пара в топ-5 ИЛИ среди соседей ответа.
    hit_neighbors = None
    if question.expect_answer:
        hit_neighbors = hit or any(
            item.get("document") == ref.doc and item.get("page") == ref.page
            for item in (getattr(answer, "neighbors", None) or [])
            for ref in refs)
    return {
        "id": question.id, "mode": question.mode,
        "status": question.status, "question": question.question,
        "aircraft_type": question.aircraft_type, "ata": question.ata,
        "expected_doc": question.expected_doc,
        "expected_pages": list(question.expected_pages),
        "acceptable": [{"doc": ref.doc, "pages.page": ref.page}
                       for ref in question.acceptable],
        "key_facts": list(question.key_facts),
        "expected_behavior": question.expected_behavior,
        "verified_by": question.verified_by,
        "verified_at": question.verified_at,
        "source_note": question.source_note,
        "notes": question.notes,
        "refusal": refusal,
        "refusal_reason": answer.reason if refusal else "",
        "verified": all_verified(checks) and not refusal,
        "latency_ms": round(latency_ms, 2),
        "top5": top5, "citations": citations,
        "hit": hit, "doc_hit": doc_hit,
        "hit_at_5_with_neighbors": hit_neighbors,
        # К-21: шаг выбора книги двигателя — отдельный исход, не ответ и
        # не уточнение: цитат на нём нет, поэтому в hit_at_5 он не входит.
        "engine_choice": bool(getattr(answer, "engine_choice", None)),
        "neighbors": list(getattr(answer, "neighbors", None) or []),
        "correct_refusal": refusal if question.expect_refusal else None,
        "wrong_refusal": refusal if question.expect_answer else None,
    }


def _ratio(numerator: int, denominator: int) -> float | None:
    """Доля с n; при пустом знаменателе — None («n/a», правка 1)."""
    return numerator / denominator if denominator else None


def _row_behavior(row: dict) -> str:
    """Ожидаемое поведение строки (К-4г).

    У старых записей поля нет — поведение выводится по наличию листов,
    поэтому refusal-метрики считаются как раньше. ``partial`` без
    подтверждённого листа не попадает ни в answerable, ни в отказ.
    """
    behavior = row.get("expected_behavior") or ""
    if behavior:
        return behavior
    return "answer" if row["expected_pages"] else "refuse"


def _bucket_metrics(subset: list[dict]) -> dict[str, dict]:
    """Метрики по одной группе (mode или весь набор) со счётчиками n."""
    ready = [row for row in subset if row["status"] == "ready"]
    # К-21: строки шага «выбор книги двигателя» — отдельный исход: цитат и
    # листов на шаге нет, поэтому промахом hit_at_5 они не считаются
    # (иначе правильное поведение на p21/p04 попало бы в misses).
    engine_rows = [row for row in ready if row.get("engine_choice")]
    answerable = [row for row in ready
                  if _row_behavior(row) in ("answer", "partial")
                  and row["expected_pages"]
                  and not row.get("engine_choice")]
    out_of_corpus = [row for row in ready if _row_behavior(row) == "refuse"]
    # Деление отказа (Ф1.3б.1, как на полигоне gates_polygon_f13b.py):
    # «найденные» — правильный лист в топ-5, «промахи» — его не было.
    found = [row for row in answerable if row["hit"]]
    missed = [row for row in answerable if row["hit"] is False]
    ok_citations = sum(1 for row in ready
                       for item in row["citations"] if item["ok"])
    total_citations = sum(len(row["citations"]) for row in ready)
    latencies = [row["latency_ms"] for row in ready]
    return {
        "hit_at_5": {
            "value": _ratio(sum(1 for row in answerable if row["hit"]),
                            len(answerable)), "n": len(answerable)},
        "doc_hit_at_5": {
            "value": _ratio(sum(1 for row in answerable
                                if row.get("doc_hit")),
                            len(answerable)), "n": len(answerable)},
        # Ф1.7: рядом с hit_at_5, отдельно от неё; hit_at_5 не переопределяется.
        "hit_at_5_with_neighbors": {
            "value": _ratio(sum(1 for row in answerable
                                if row.get("hit_at_5_with_neighbors")),
                            len(answerable)), "n": len(answerable)},
        "citation_precision": {
            "value": _ratio(ok_citations, total_citations),
            "n": total_citations, "ok": ok_citations},
        "refusal_recall": {
            "value": _ratio(sum(1 for row in out_of_corpus
                                if row["correct_refusal"]),
                            len(out_of_corpus)), "n": len(out_of_corpus)},
        "refusal_false_on_found": {
            "value": _ratio(sum(1 for row in found
                                if row["wrong_refusal"]),
                            len(found)), "n": len(found)},
        "refusal_on_miss": {
            "value": _ratio(sum(1 for row in missed
                                if row["wrong_refusal"]),
                            len(missed)), "n": len(missed)},
        # Сводный (как раньше): смесь on_found и on_miss; контроль
        # ложных отказов — по refusal_false_on_found (Ф1.3б.1).
        "refusal_false": {
            "value": _ratio(sum(1 for row in answerable
                                if row["wrong_refusal"]),
                            len(answerable)), "n": len(answerable)},
        "latency_median_ms": {
            "value": statistics.median(latencies) if latencies else None,
            "n": len(latencies)},
    }


def compute_metrics(rows: list[dict]) -> dict[str, dict[str, dict]]:
    """Метрики по каждому mode отдельно и по итогу (ключ «summary»)."""
    groups = [(mode, [row for row in rows if row["mode"] == mode])
              for mode in MODES]
    groups.append(("summary", rows))
    return {mode: _bucket_metrics(subset) for mode, subset in groups}


def _clip(text: str, width: int) -> str:
    """Обрезать строку под колонку таблицы."""
    return text if len(text) <= width else text[: width - 1] + "…"


def _pages_str(pages: list[int]) -> str:
    """Листы через запятую; пусто — тире."""
    return ", ".join(str(page) for page in pages) if pages else "—"


def _fmt_share(entry: dict) -> str:
    """Доля вида «0.750 (n=8)» либо «n/a» при пустом знаменателе."""
    return "n/a" if entry["value"] is None else \
        f"{entry['value']:.3f} (n={entry['n']})"


def _fmt_ms(entry: dict) -> str:
    """Медиана в мс либо «n/a»."""
    return "n/a" if entry["value"] is None else \
        f"{entry['value']:.1f} мс (n={entry['n']})"


def render_table(rows: list[dict], metrics: dict[str, dict]) -> str:
    """Человекочитаемая таблица: строка на вопрос + блок метрик + todo."""
    ready_n = sum(1 for row in rows if row["status"] == "ready")
    lines = [f"Золотой прогон: всего {len(rows)} "
             f"(ready {ready_n}, todo {len(rows) - ready_n})", ""]
    lines.append(f"{'id':<5} {'mode':<8} {'ст':<10} {'вопрос':<36} "
                 f"{'ожидания (документ: листы)':<42} {'hit':<4} "
                 f"{'цит':<5} {'лат,мс':>8}")
    for row in rows:
        behavior = _row_behavior(row)
        if row["status"] == "todo":
            expectations = "— (todo)"
        elif row["status"] == "superseded":
            expectations = "— (superseded)"
        elif row["expected_pages"]:
            expectations = (f"{_clip(row['expected_doc'] or 'acceptable', 30)}: "
                            f"{_pages_str(row['expected_pages'])}")
        elif behavior == "clarify":
            expectations = "уточнение (без листа)"
        elif behavior == "partial":
            expectations = "частичный (лист не задан)"
        else:
            expectations = "вне корпуса"
        hit = {None: "—", True: "да", False: "нет"}[row["hit"]]
        if row.get("engine_choice"):
            # К-21: на шаге выбора книги листа нет — это не промах.
            hit = "книга"
        ok = sum(1 for item in row["citations"] if item["ok"])
        cited = f"{ok}/{len(row['citations'])}"
        lines.append(
            f"{row['id']:<5} {row['mode']:<8} {row['status']:<10} "
            f"{_clip(row['question'], 36):<36} {expectations:<42} "
            f"{hit:<4} {cited:<5} {row['latency_ms']:>8.1f}")
    lines += ["", "Метрики: значение (n); n/a — пустой знаменатель, "
              "не единица."]
    lines.append(f"{'mode':<10} {'hit_at_5':<14} "
                 f"{'h5+соседи':<16} "
                 f"{'doc_hit@5':<14} {'citation_prec':<14} "
                 f"{'refus_recall':<14} {'false_found':<14} "
                 f"{'on_miss':<14} {'refus_false(свод)':<18} "
                 f"{'median_лат':<14}")
    for mode in (*MODES, "summary"):
        block = metrics[mode]
        lines.append(
            f"{mode:<10} {_fmt_share(block['hit_at_5']):<14} "
            f"{_fmt_share(block['hit_at_5_with_neighbors']):<16} "
            f"{_fmt_share(block['doc_hit_at_5']):<14} "
            f"{_fmt_share(block['citation_precision']):<14} "
            f"{_fmt_share(block['refusal_recall']):<14} "
            f"{_fmt_share(block['refusal_false_on_found']):<14} "
            f"{_fmt_share(block['refusal_on_miss']):<14} "
            f"{_fmt_share(block['refusal_false']):<18} "
            f"{_fmt_ms(block['latency_median_ms']):<14}")
    engine_ids = [row["id"] for row in rows
                  if row.get("engine_choice") and row["status"] == "ready"]
    if engine_ids:
        lines += ["", "Шаг выбора книги двигателя (ask_engine) — не в "
                      f"hit_at_5, листа на шаге нет: {', '.join(engine_ids)}"]
    todos = [row for row in rows if row["status"] == "todo"]
    if todos:
        lines += ["", f"todo-вопросы ({len(todos)} шт.) — в метриках не "
                      "считаются, ожидания заполняет владелец:"]
        for row in todos:
            lines.append(f"  {row['id']}  {row['mode']:<8} "
                         f"{_clip(row['question'], 70)}")
    superseded = [row for row in rows if row["status"] == "superseded"]
    if superseded:
        lines += ["", f"superseded ({len(superseded)} шт.) — заменены "
                      "другой записью, в метриках не считаются:"]
        for row in superseded:
            lines.append(f"  {row['id']}  {row['mode']:<8} "
                         f"{_clip(row['question'], 50)}  ← "
                         f"{row.get('source_note', '')}")
    return "\n".join(lines)


def _counts(rows: list[dict]) -> dict[str, int]:
    """Короткая сводка по набору для отчёта (К-4г: поведение и замены)."""
    ready = [row for row in rows if row["status"] == "ready"]
    behaviors = [_row_behavior(row) for row in ready]
    return {
        "total": len(rows),
        "ready": len(ready),
        "todo": sum(1 for row in rows if row["status"] == "todo"),
        "superseded": sum(1 for row in rows if row["status"] == "superseded"),
        "expect_answer": behaviors.count("answer") + behaviors.count("partial"),
        "expect_refusal": behaviors.count("refuse"),
        "clarify": behaviors.count("clarify"),
        # К-21: строки, где вместо ответа был шаг выбора книги двигателя.
        "ask_engine": sum(1 for row in ready if row.get("engine_choice")),
        "partial_without_refs": sum(
            1 for row in ready
            if _row_behavior(row) == "partial" and not row["expected_pages"]),
    }


def save_report(report_path: str | Path, rows: list[dict],
                metrics: dict[str, dict], meta: dict) -> Path:
    """Записать JSON-отчёт (UTF-8, ensure_ascii=False)."""
    path = Path(report_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "meta": {
            **meta,
            "generated_at": datetime.now(timezone.utc).isoformat(
                timespec="seconds"),
        },
        "counts": _counts(rows),
        "metrics": metrics,
        "questions": rows,
        "todo": [{"id": row["id"], "question": row["question"]}
                 for row in rows if row["status"] == "todo"],
        # К-4г: заменённые записи — отдельным блоком, в метрики не входят.
        "superseded": [{"id": row["id"], "question": row["question"],
                        "source_note": row.get("source_note", "")}
                       for row in rows if row["status"] == "superseded"],
    }
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    return path


def main(argv: list[str] | None = None) -> int:
    """Ручной запуск: ``python tests/golden/metrics.py [путь_к_БД]``.

    Копия БД в темп-каталоге, холостой прогрев, весь набор вопросов,
    таблица с метриками и отчёт ``reports/golden_run.json``. Код 0 —
    прогон завершён; сами метрики могут быть низкими — это их дело
    показывать.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    source = Path(argv[0]) if argv else DEFAULT_STORE_PATH
    if not source.is_file():
        print(f"error: нет базы: {source}", file=sys.stderr)
        return 2
    questions = load_questions()
    with tempfile.TemporaryDirectory(prefix="golden_run_") as tmp:
        store_copy = Path(tmp) / "graph.db"
        copy_store(source, store_copy)
        rows, meta = run_all(store_copy, questions)
    meta = {**meta, "source_store": str(source.resolve()),
            "questions_file": str(DEFAULT_QUESTIONS_PATH)}
    metrics = compute_metrics(rows)
    report_path = save_report(DEFAULT_REPORT_PATH, rows, metrics, meta)
    print(render_table(rows, metrics))
    print(f"Отчёт: {report_path}")
    return 0


if __name__ == "__main__":  # скриптовый запуск без pytest
    raise SystemExit(main())