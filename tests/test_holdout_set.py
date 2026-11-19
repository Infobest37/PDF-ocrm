"""Тест карточки К-14: замороженный holdout-набор (20 записей, решение Р5).

Что проверяется без запуска поиска (быстро, без БД):
- файл ``tests/golden/holdout.toml`` читается загрузчиком золотого набора
  (та же схема обязательных и необязательных полей);
- 20 записей, распределение 8 explain | 7 procedure | 5 fault, все
  ``ready`` и все ожидают ответ с одной допустимой парой (документ, лист);
- SHA256 файла совпадает с закреплённым значением — набор заморожен:
  любая правка ломает этот тест;
- пересечений с ``tests/golden/questions.toml`` нет ни по паре
  (документ, лист), ни по тексту вопроса в нормализованном виде.

Сам прогон набора — отдельно: ``venv\\Scripts\\python.exe
tools\\holdout_run.py`` → ``reports/holdout_run.json``.
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HOLDOUT_PATH = REPO_ROOT / "tests" / "golden" / "holdout.toml"
QUESTIONS_PATH = REPO_ROOT / "tests" / "golden" / "questions.toml"

#: Заморозка (Р5): SHA256 содержимого ``tests/golden/holdout.toml``
#: (переводы строк приведены к LF — ``core.autocrlf`` на Windows может
#: отдать файл с CRLF). Совпадает с константой в ``tools/holdout_run.py``;
#: менять только новой карточкой.
HOLDOUT_SHA256 = (
    "0c8140d2a365f59b8736e417bd28135051038cc57a508feed065dd3101ed7e94"
)
EXPECTED_TOTAL = 20
EXPECTED_PER_MODE: dict[str, int] = {
    "explain": 8, "procedure": 7, "fault": 5,
}

NON_WORD = re.compile(r"[^0-9a-zа-я]+")


def _load_metrics():
    """Загрузить ``tests/golden/metrics.py`` без пакета (нет __init__)."""
    path = REPO_ROOT / "tests" / "golden" / "metrics.py"
    spec = importlib.util.spec_from_file_location("golden_metrics_holdout",
                                                  path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses при строковых аннотациях ищет модуль в sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _norm(text: str) -> str:
    """Текст вопроса для сверки на пересечения: нижний регистр, ё→е."""
    lowered = text.lower().replace("ё", "е")
    return NON_WORD.sub(" ", lowered).strip()


@pytest.fixture(scope="module")
def metrics():
    """Модуль метрик (загрузчик вопросов) для всех тестов модуля."""
    return _load_metrics()


@pytest.fixture(scope="module")
def holdout(metrics):
    """Записи holdout-набора, прочитанные штатным загрузчиком."""
    return metrics.load_questions(HOLDOUT_PATH)


def test_holdout_frozen_sha256():
    """Набор заморожен: SHA256 содержимого равен закреплённому (Р5)."""
    data = HOLDOUT_PATH.read_bytes().replace(b"\r\n", b"\n")
    actual = hashlib.sha256(data).hexdigest()
    assert actual == HOLDOUT_SHA256, (
        f"holdout.toml изменён: sha256 {actual}, закреплён {HOLDOUT_SHA256}")


def test_holdout_size_and_modes(holdout):
    """20 записей, распределение по mode, все готовы и ждут ответ."""
    assert len(holdout) == EXPECTED_TOTAL
    per_mode = {mode: sum(1 for q in holdout if q.mode == mode)
                for mode in EXPECTED_PER_MODE}
    assert per_mode == EXPECTED_PER_MODE
    for question in holdout:
        assert question.status == "ready", question.id
        assert question.expect_answer, question.id
        assert not question.expect_refusal, question.id
        assert question.acceptable, question.id
        assert [ref.page for ref in question.acceptable] == \
            list(question.expected_pages), question.id
        assert question.key_facts, question.id


def test_holdout_no_overlap_with_golden(holdout, metrics):
    """Пересечений с золотым набором нет: ни пар (документ, лист), ни текста."""
    golden = metrics.load_questions(QUESTIONS_PATH)
    golden_pairs = {(ref.doc, ref.page) for q in golden
                    for ref in q.answer_refs}
    holdout_pairs = {(ref.doc, ref.page) for q in holdout
                     for ref in q.acceptable}
    shared_pairs = holdout_pairs & golden_pairs
    assert not shared_pairs, f"общие листы с золотым набором: {shared_pairs}"
    golden_texts = {_norm(q.question) for q in golden}
    shared_texts = [q.id for q in holdout if _norm(q.question) in golden_texts]
    assert not shared_texts, f"тот же текст вопроса, что в золотом наборе: {shared_texts}"
