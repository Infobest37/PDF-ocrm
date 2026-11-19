"""Тест карточки 0.1: золотой набор и автотест метрик.

Что делает test_golden_run:
- копирует ``graph.db`` в темп-каталог (рабочая БД не открывается —
  правка 4 владельца);
- выполняет один холостой прогрев-запрос вне учёта (правка 3);
- прогоняет 70 вопросов ``tests/golden/questions.toml`` через цепочку CLI
  ``ask`` (``build_answer`` + ``verify_citations``) на копии;
- печатает человекочитаемую таблицу (видна с ``pytest -s`` либо
  отдельным запуском ``venv\\Scripts\\python.exe tests\\golden\\metrics.py``)
  и пишет ``reports/golden_run.json``;
- проверяет только структуру: 70 строк, отчёт записан, у метрик n,
  счётчики графа на копии не изменились. Порогов нет — низкая метрика
  показывается, но не валит сборку; блокирующие пороги появятся в
  Фазе 1.

Формат TOML вместо YAML по согласованию владельца: pyyaml не
добавляется, читается стандартный :mod:`tomllib`.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
QUESTIONS_PATH = REPO_ROOT / "tests" / "golden" / "questions.toml"
STORE_SOURCE = REPO_ROOT / "graph.db"
REPORT_PATH = REPO_ROOT / "reports" / "golden_run.json"

#: Метрики карточки 0.1 + doc_hit_at_5 (Ф1.1) + деление отказа
#: (refusal_false_on_found/refusal_on_miss, Ф1.3б.1); по каждой печатается n.
#: ``refusal_false`` остаётся сводным (смесь ложных и обязательных отказов).
#: Ф1.7: hit_at_5_with_neighbors — окно соседних листов, рядом с hit_at_5,
#: hit_at_5 не переопределяется.
PLANNED_METRICS = (
    "hit_at_5", "hit_at_5_with_neighbors", "doc_hit_at_5",
    "citation_precision",
    "refusal_recall", "refusal_false", "refusal_false_on_found",
    "refusal_on_miss", "latency_median_ms",
)

#: Полный размер золотого набора (карточка Ф1.0 + Ф1.18 + К-4г + К-10: живые
#: вопросы владельца v05–v12 и ловушки t01–t14; из 70 записей 4 —
#: superseded (e04, e05, f09, p07), 0 — todo, в метриках считаются 66).
EXPECTED_TOTAL = 70

#: Распределение записей golden-набора по mode (карточка Ф1.0 + Ф1.18 +
#: К-4г: 31 explain | 13 fault | 26 procedure; superseded и todo входят
#: в общий счёт).
EXPECTED_PER_MODE: dict[str, int] = {
    "explain": 31, "fault": 13, "procedure": 26,
}


def _load_metrics():
    """Загрузить tests/golden/metrics.py без пакета (нет __init__)."""
    path = REPO_ROOT / "tests" / "golden" / "metrics.py"
    spec = importlib.util.spec_from_file_location("golden_metrics", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses при строковых аннотациях ищет модуль в sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def metrics():
    """Модуль метрик для всех тестов модуля."""
    return _load_metrics()


@pytest.fixture(scope="module")
def store_copy(tmp_path_factory, metrics):
    """Копия graph.db в темп-каталоге; рабочая БД остаётся нетронутой."""
    if not STORE_SOURCE.is_file():
        pytest.skip("graph.db отсутствует в корне проекта")
    copy_dir = tmp_path_factory.mktemp("golden_db")
    target = copy_dir / "graph.db"
    metrics.copy_store(STORE_SOURCE, target)
    return target


def _write_questions(tmp_path: Path, body: str, name: str = "broken.toml") -> Path:
    """Записать фрагмент TOML в темп-файл для проверки валидации."""
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def _entry(id_text: str, mode: str = "explain", status: str = "todo",
           expected_doc: str = "", pages: str = "[]") -> str:
    """Корректная по остальным полям запись TOML для тестов валидации."""
    return (
        "\n[[question]]\n"
        f"id = {id_text!r}\n"
        f"mode = {mode!r}\n"
        f"status = {status!r}\n"
        'question = "вопрос"\n'
        'aircraft_type = "Ми-8МТВ"\n'
        'ata = ""\n'
        f"expected_doc = {expected_doc!r}\n"
        f"expected_pages = {pages}\n"
        'notes = ""\n'
    )


# ==== ТЕСТ-ЧАСТЬ 2: негативная валидация загрузчика ====
def test_loader_full_set(metrics):
    """Размер EXPECTED_TOTAL/EXPECTED_PER_MODE; id уникальны; ready валидны."""
    questions = metrics.load_questions(QUESTIONS_PATH)
    assert len(questions) == EXPECTED_TOTAL
    modes = [item.mode for item in questions]
    for mode, count in EXPECTED_PER_MODE.items():
        assert modes.count(mode) == count
    ready = [item for item in questions if item.in_metrics]
    # К-4г: вне метрик — todo-заглушки и superseded-записи. К-10 закрыла
    # последние todo, поэтому проверяется только наличие superseded и
    # отсутствие посторонних статусов.
    outside = [item for item in questions if not item.in_metrics]
    assert ready and outside
    assert all(item.status in ("todo", "superseded") for item in outside)
    assert any(item.is_superseded for item in outside)
    ids = [item.id for item in questions]
    assert len(set(ids)) == len(ids)
    for item in ready:
        if item.expect_answer:
            # К-4г: ожидание задаётся документом либо парами acceptable;
            # у partial без подтверждённого листа ожиданий нет.
            refs = item.answer_refs
            if not refs:
                assert item.expected_behavior == "partial"
                continue
            assert item.expected_pages
            # Пустой expected_doc допустим, когда acceptable охватывает
            # несколько документов — тогда ожидание задано только парами.
            assert item.expected_doc or len({ref.doc for ref in refs}) > 1
        else:
            # Не ждём ответа: вне корпуса (refuse) или clarify.
            assert not item.expected_pages and not item.acceptable


def test_loader_duplicate_id(tmp_path, metrics):
    """Дубль id — ValueError с номерами записей."""
    body = _entry("q1") + _entry("q1", mode="fault")
    with pytest.raises(ValueError, match="дубль id 'q1'"):
        metrics.load_questions(_write_questions(tmp_path, body))


def test_loader_missing_field(tmp_path, metrics):
    """Пропуск обязательного поля — ValueError, названо поле."""
    body = "\n[[question]]\nid = \"q1\"\nmode = \"explain\"\n" \
           "status = \"todo\"\nquestion = \"вопрос\"\n" \
           "aircraft_type = \"Ми-8МТВ\"\nexpected_doc = \"\"\n" \
           "expected_pages = []\nnotes = \"\"\n"
    with pytest.raises(ValueError, match="ata"):
        metrics.load_questions(_write_questions(tmp_path, body))


def test_loader_bad_mode(tmp_path, metrics):
    """Недопустимый mode — ValueError."""
    with pytest.raises(ValueError, match="mode"):
        metrics.load_questions(
            _write_questions(tmp_path, _entry("q1", mode="chat")))


# --- Диагностика отказа 0.1г: семантика refusal-метрик -------------------

def _refusal_row(qid: str, mode: str, refusal: bool,
                 expected_pages: list[int], latency_ms: float = 90.0,
                 ok_citations: int = 0, total_citations: int = 0,
                 hit: bool | None = None, status: str = "ready",
                 behavior: str = "") -> dict:
    """Синтетическая строка прогона с полями, нужными compute_metrics.

    correct_refusal/wrong_refusal заполняются как в real-прогоне
    (metrics.py: refus — if expect_refusal, wrong_refusal — if expect_answer).
    ``status``/``behavior`` (К-4г) позволяют проверить исключение
    superseded- и clarify-строк из метрик.
    """
    refus_known = not expected_pages
    answer_known = bool(expected_pages)
    return {
        "id": qid, "mode": mode, "status": status,
        "question": f"вопрос {qid}", "aircraft_type": "Ми-8МТВ",
        "ata": "", "expected_doc": "" if refus_known else f"{qid}.pdf",
        "expected_pages": expected_pages, "notes": "",
        "refusal": refusal,
        "refusal_reason": "нет подтверждений в документах" if refusal else "",
        "verified": False if refusal and total_citations == 0 else True,
        "latency_ms": latency_ms,
        "top5": [], "citations": [  # имитация проверенных цитат ответа
            {"ok": True, "reason": ""}
            for _ in range(total_citations)],
        "hit": hit,
        "correct_refusal": refusal if refus_known else None,
        "wrong_refusal": refusal if answer_known else None,
        "expected_behavior": behavior,
    }


def test_refusal_recall_counts_true_refusals(metrics):
    """refusal_recall = доля внекорпусных, у которых answer.refusal True.

    Фиксация достоверности (0.1г): формулировка «вопрос вне корпуса»
    должна превращаться в отказ только при фактическом refusal=True;
    перевёрнутая формула или счёт пустой выдачи дают ложь — тест валит.
    """
    rows = [
        _refusal_row("f10", "fault", refusal=False, expected_pages=[]),
        _refusal_row("e11", "explain", refusal=True, expected_pages=[]),
        _refusal_row("p11", "procedure", refusal=False, expected_pages=[]),
    ]
    block = metrics.compute_metrics(rows)["summary"]["refusal_recall"]
    assert block == {"value": 1 / 3, "n": 3}
    none_refusals = [
        _refusal_row("p12", "procedure", refusal=False, expected_pages=[]),
    ]
    block = metrics.compute_metrics(none_refusals)["summary"]["refusal_recall"]
    assert block == {"value": 0.0, "n": 1}


def test_refusal_false_counts_refusals_on_answerable(metrics):
    """refusal_false = доля корпусных (с известным листом), получивших отказ."""
    rows = [
        _refusal_row("q_ok", "explain", refusal=False, expected_pages=[30],
                     total_citations=3, hit=True),
        _refusal_row("q_refused", "fault", refusal=True, expected_pages=[9],
                     total_citations=0, hit=False),
    ]
    block = metrics.compute_metrics(rows)["summary"]["refusal_false"]
    assert block == {"value": 0.5, "n": 2}


def test_refusal_split_separates_on_found_from_on_miss(metrics):
    """Ф1.3б.1: деление отказа — как на полигоне tools/gates_polygon_f13b.py.

    ``refusal_false_on_found`` — отказ при правильном листе в топ-5
    (ложный, требование 0.00); ``refusal_on_miss`` — доля промахов, где
    отказ отдан (обязательный); сводный ``refusal_false`` = смесь обоих.
    Негативы (пустые ожидания) не попадают ни в on_found, ни в on_miss.
    """
    rows = [
        _refusal_row("q_found_ok", "explain", refusal=False,
                     expected_pages=[30], total_citations=3, hit=True),
        _refusal_row("q_found_refused", "fault", refusal=True,
                     expected_pages=[9], total_citations=0, hit=True),
        _refusal_row("q_miss_refused", "procedure", refusal=True,
                     expected_pages=[5], total_citations=0, hit=False),
        _refusal_row("q_miss_answered", "explain", refusal=False,
                     expected_pages=[7], total_citations=2, hit=False),
        _refusal_row("e_ooc", "explain", refusal=False, expected_pages=[]),
    ]
    summary = metrics.compute_metrics(rows)["summary"]
    assert summary["refusal_false_on_found"] == {"value": 0.5, "n": 2}
    assert summary["refusal_on_miss"] == {"value": 0.5, "n": 2}
    # Сводный смешивает оба класса: 2 отказанных из 4 корпусных.
    assert summary["refusal_false"] == {"value": 0.5, "n": 4}
    # Негативы остались только в refusal_recall.
    assert summary["refusal_recall"] == {"value": 0.0, "n": 1}


def test_refusal_rows_use_out_of_corpus_denominator_only(metrics):
    """Внекорпусные не попадают в refusal_false, а корпусные — в refusal_recall."""
    rows = [
        _refusal_row("e11", "explain", refusal=False, expected_pages=[]),
        _refusal_row("q_ok", "fault", refusal=False, expected_pages=[11],
                     total_citations=1, hit=True),
    ]
    summary = metrics.compute_metrics(rows)["summary"]
    assert summary["refusal_recall"] == {"value": 0.0, "n": 1}
    assert summary["refusal_false"] == {"value": 0.0, "n": 1}


def test_ready_with_doc_but_no_pages_rejected(tmp_path, metrics):
    """ready с expected_doc, но без листов — ошибка (не внекорпусный)."""
    with pytest.raises(ValueError, match="expected_doc"):
        metrics.load_questions(
            _write_questions(tmp_path, _entry("q1", status="ready",
                                              expected_doc="РЭ1")))


def test_golden_run(store_copy, metrics):
    """Полный прогон 34 вопросов на копии БД: отчёт и структура.

    Только структурные проверки без порогов: количество строк,
    записанный отчёт, согласованность value/n у метрик, неизменность
    счётчиков графа на КОПИИ (stats_equal).
    """
    questions = metrics.load_questions(QUESTIONS_PATH)
    rows, meta = metrics.run_all(store_copy, questions)
    assert meta["stats_equal"] is True
    metrics_value = metrics.compute_metrics(rows)
    print(metrics.render_table(rows, metrics_value))
    meta_full = {
        **meta,
        "source_store": str(STORE_SOURCE.resolve()),
        "questions_file": str(QUESTIONS_PATH),
    }
    report_path = metrics.save_report(REPORT_PATH, rows, metrics_value,
                                      meta_full)
    assert len(rows) == len(questions) == EXPECTED_TOTAL
    with open(report_path, encoding="utf-8") as handle:
        payload = json.load(handle)
    assert payload["counts"]["total"] == EXPECTED_TOTAL
    assert payload["todo"] == [{"id": row.id, "question": row.question}
                               for row in questions if row.status == "todo"]
    assert payload["superseded"] == [
        {"id": row.id, "question": row.question, "source_note": row.source_note}
        for row in questions if row.is_superseded]
    assert [item["id"] for item in payload["superseded"]] == [
        "e04", "e05", "f09", "p07"]
    assert payload["counts"]["superseded"] == 4
    assert payload["counts"]["ready"] == sum(1 for row in questions
                                             if row.in_metrics)
    assert payload["counts"]["clarify"] > 0
    assert payload["counts"]["partial_without_refs"] > 0
    assert payload["counts"]["expect_answer"] > 0
    assert payload["counts"]["expect_refusal"] > 0
    for group_name in (*metrics.MODES, "summary"):
        block = payload["metrics"][group_name]
        for metric_name in PLANNED_METRICS:
            entry = block[metric_name]
            assert (entry["value"] is None) == (entry["n"] == 0), \
                f"{group_name}/{metric_name}: value/n рассинхронизация"


# ==== К-4г: superseded, clarify и acceptable ==============================
def test_loader_superseded_requires_source_note(tmp_path, metrics):
    """superseded без source_note — ValueError: замена не объяснена."""
    body = _entry("q1") + _entry("q2", status="superseded")
    with pytest.raises(ValueError, match="superseded без source_note"):
        metrics.load_questions(_write_questions(tmp_path, body))


def test_loader_superseded_loaded_but_not_measured(tmp_path, metrics):
    """superseded загружается, но не в метриках и не ждёт ни ответа, ни отказа."""
    body = _entry("q1", status="ready", expected_doc="РЭ1", pages="[38]") + \
        _entry("q2", status="superseded") + \
        '\nsource_note = "заменён q1"\n'
    questions = metrics.load_questions(_write_questions(tmp_path, body))
    old = questions[1]
    assert old.status == "superseded" and old.is_superseded
    assert old.in_metrics is False
    assert old.expect_answer is False and old.expect_refusal is False


def test_superseded_rows_excluded_from_metrics(metrics):
    """Строка superseded не попадает в знаменатель hit_at_5 и refusal-метрик."""
    rows = [
        _refusal_row("now", "explain", refusal=False, expected_pages=[30],
                     total_citations=2, hit=True),
        _refusal_row("old", "explain", refusal=False, expected_pages=[9],
                     hit=False, status="superseded", behavior="answer"),
        _refusal_row("old_ooc", "explain", refusal=False, expected_pages=[],
                     status="superseded", behavior="refuse"),
    ]
    summary = metrics.compute_metrics(rows)["summary"]
    assert summary["hit_at_5"] == {"value": 1.0, "n": 1}
    assert summary["refusal_recall"] == {"value": None, "n": 0}
    assert summary["refusal_false"] == {"value": 0.0, "n": 1}


def test_clarify_rows_excluded_from_hit_and_refusal(metrics):
    """clarify не входит ни в hit_at_5, ни в refusal-метрики (К-4г)."""
    rows = [
        _refusal_row("ans", "fault", refusal=False, expected_pages=[11],
                     total_citations=1, hit=True),
        _refusal_row("clar", "fault", refusal=True, expected_pages=[],
                     behavior="clarify"),
    ]
    summary = metrics.compute_metrics(rows)["summary"]
    assert summary["hit_at_5"] == {"value": 1.0, "n": 1}
    assert summary["refusal_recall"] == {"value": None, "n": 0}
    assert summary["refusal_false"] == {"value": 0.0, "n": 1}


def test_partial_without_refs_not_in_hit_denominator(metrics):
    """partial без подтверждённого листа не считается ни ответом, ни отказом."""
    rows = [
        _refusal_row("part", "procedure", refusal=True, expected_pages=[],
                     behavior="partial"),
        _refusal_row("ans", "procedure", refusal=False, expected_pages=[12],
                     total_citations=1, hit=True),
    ]
    summary = metrics.compute_metrics(rows)["summary"]
    assert summary["hit_at_5"] == {"value": 1.0, "n": 1}
    assert summary["refusal_recall"] == {"value": None, "n": 0}


def test_loader_derives_expectations_from_acceptable(tmp_path, metrics):
    """acceptable задаёт ожидания: пары (doc, лист) и ожидание ответа (К-4г)."""
    body = _entry("q1", status="ready") + (
        '\nacceptable = [\n'
        '  { doc = "РЭ1.pdf", "pages.page" = 38 },\n'
        '  { doc = "РЭ1.pdf", "pages.page" = 40 },\n'
        ']\n'
        'expected_behavior = "answer"\n')
    questions = metrics.load_questions(_write_questions(tmp_path, body))
    item = questions[0]
    assert item.expected_doc == "РЭ1.pdf"
    assert item.expected_pages == (38, 40)
    assert item.expect_answer is True
    assert [(ref.doc, ref.page) for ref in item.answer_refs] == \
        [("РЭ1.pdf", 38), ("РЭ1.pdf", 40)]