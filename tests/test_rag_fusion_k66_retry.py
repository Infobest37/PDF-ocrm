"""К-66: один повтор при обрыве по лимиту или пустом ответе модели.

Почему повтор, а не подъём лимита. Замер 01.12.2026 (6 записей × 3
стратегии, `%TEMP%\\AIENG\\exp_tokens_v2.json`): лимит 2500 без повторов
дал 5 непустых ответов из 6, лимит 2500 с одним повтором — 6 из 6 при
0.72 токена на знак, лимит 8000 с повтором — тоже 6 из 6, но 2.22
токена на знак. Пустой ответ недетерминирован, поэтому лечится повтором.

Здесь проверяется только проводка: обрыв и пустой ответ повторяются
один раз, обычный ответ — нет, второй обрыв возвращается как есть,
два обрыва подряд не дают бесконечных вызовов.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pdfgraph import rag_fusion  # noqa: E402
from pdfgraph.gui.settings import LLMSettings  # noqa: E402

SETTINGS = LLMSettings(
    base_url="http://127.0.0.1:9/v1", api_key="test-key",
    model="test-model", temperature=0.0, max_tokens=2500)


def _body(content: str, finish: str = "stop") -> dict:
    """Ответ OpenAI-совместимого сервера с заданным текстом и причиной."""
    return {"choices": [{"message": {"content": content},
                         "finish_reason": finish}]}


def test_truncated_answer_is_retried(monkeypatch):
    """Обрыв по лимиту: второй вызов и возврат его текста."""
    replies = [_body("оборванный", "length"), _body("полный ответ")]
    calls = []

    def fake_post(url, payload, headers, timeout=None):
        calls.append(payload)
        return replies[len(calls) - 1]

    monkeypatch.setattr(rag_fusion, "_post_json", fake_post)
    text = rag_fusion._call_llm(SETTINGS, [{"role": "user", "content": "в"}])

    assert text == "полный ответ"
    assert len(calls) == 2
    # Лимит не меняется между вызовами (К-66: повтор, не подъём лимита).
    assert {call["max_tokens"] for call in calls} == {2500}


def test_empty_answer_is_retried(monkeypatch):
    """Пустой текст: второй вызов, а не ошибка «пустой ответ»."""
    replies = [_body("   "), _body("ответ со второго раза")]
    calls = []

    def fake_post(url, payload, headers, timeout=None):
        calls.append(payload)
        return replies[len(calls) - 1]

    monkeypatch.setattr(rag_fusion, "_post_json", fake_post)
    text = rag_fusion._call_llm(SETTINGS, [{"role": "user", "content": "в"}])

    assert text == "ответ со второго раза"
    assert len(calls) == 2


def test_normal_answer_is_not_retried(monkeypatch):
    """Обычный ответ: ровно один вызов."""
    calls = []

    def fake_post(url, payload, headers, timeout=None):
        calls.append(payload)
        return _body("обычный ответ")

    monkeypatch.setattr(rag_fusion, "_post_json", fake_post)
    assert rag_fusion._call_llm(
        SETTINGS, [{"role": "user", "content": "в"}]) == "обычный ответ"
    assert len(calls) == 1


def test_second_truncation_returns_text_without_third_call(monkeypatch):
    """Обрыв и после повтора: два вызова, текст отдан, без третьего."""
    calls = []

    def fake_post(url, payload, headers, timeout=None):
        calls.append(payload)
        return _body("частичный", "length")

    monkeypatch.setattr(rag_fusion, "_post_json", fake_post)
    assert rag_fusion._call_llm(
        SETTINGS, [{"role": "user", "content": "в"}]) == "частичный"
    assert len(calls) == 2


def test_two_empty_answers_still_raise(monkeypatch):
    """Два пустых ответа подряд — честная ошибка, а не пустой текст."""
    calls = []

    def fake_post(url, payload, headers, timeout=None):
        calls.append(payload)
        return _body("")

    monkeypatch.setattr(rag_fusion, "_post_json", fake_post)
    with pytest.raises(RuntimeError, match="пустой ответ"):
        rag_fusion._call_llm(SETTINGS, [{"role": "user", "content": "в"}])
    assert len(calls) == 2
