# -*- coding: utf-8 -*-
"""К73: LLM в CLI ``ask`` — те же настройки, что у веба и GUI.

Задание карточки К73:

1. Без флагов поведение ``ask`` прежнее: ``build_answer`` вызывается без
   ``use_synthesis``/``use_rag_fusion``/``llm_settings``.
2. ``--synthesis`` передаёт настройки модели в ``build_answer`` и включает
   синтез; ``--rag-fusion`` включает LLM-расширение поиска.
3. ``--no-llm`` гасит оба флага даже при заданном ключе.
4. Формулировка для человека идёт через ``formulate_answer`` с уведомлениями
   К63/К69; сбой модели не меняет ни ответ, ни код выхода.

Сеть не дёргается: ``web_model_settings`` и ``formulate_answer`` подменяются.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pdfgraph.cli as cli_module  # noqa: E402
import pdfgraph.rag_fusion as rag_fusion  # noqa: E402
from pdfgraph.answer import Answer, Claim  # noqa: E402
from pdfgraph.query import Fragment  # noqa: E402


def fake_settings():
    """Настройки модели без сети: тот же тип, что отдаёт web_model_settings()."""
    return rag_fusion.WebModelSettings(api_key="test-key", model="test-model")


@pytest.fixture
def captured(monkeypatch):
    """Перехватывает аргументы build_answer; ответ — с одной цитатой."""
    calls: list[dict] = []

    def fake_build_answer(store, question, aircraft_type=None, answerer=None,
                          min_score=0.35, use_rag_fusion=False,
                          use_synthesis=False, llm_settings=None,
                          search_mode=None, engine=None):
        calls.append({
            "use_rag_fusion": use_rag_fusion,
            "use_synthesis": use_synthesis,
            "llm_settings": llm_settings,
        })
        fragment = Fragment(document="РТЭ кн.1.pdf", page=47,
                            system_code="023.00.00",
                            subsystem_code="023.11.30",
                            snippet="радиомаяк ПАРМ-406А",
                            char_start=0, char_end=18, score=1.0,
                            kind="page")
        return Answer(question=question,
                       claims=[Claim(text="радиомаяк ПАРМ-406А",
                                     evidence=[0])],
                       fragments=[fragment])

    monkeypatch.setattr(cli_module, "build_answer", fake_build_answer)
    return calls


@pytest.fixture
def no_key(monkeypatch):
    """Ключа модели нет — слой формулировки выключен."""
    monkeypatch.setattr(rag_fusion, "web_model_settings", lambda: None)


@pytest.fixture
def with_key(monkeypatch):
    """Ключ есть; вызов модели перехватывается в каждом тесте отдельно."""
    monkeypatch.setattr(rag_fusion, "web_model_settings", fake_settings)


def ask(args, capsys):
    """Запустить ``ask`` и вернуть (код, stdout)."""
    code = cli_module.main(args)
    return code, capsys.readouterr().out


def base_args(fx_store_path, *extra):
    """Аргументы ``ask`` для фикстурного вопроса."""
    return ["ask", "радиомаяк ПАРМ-406А", "--store", str(fx_store_path),
            *extra]




def test_без_флагов_настройки_модели_не_передаются(
        captured, fx_store_path, no_key, capsys):
    """Пункт 1: поведение по умолчанию прежнее — модель не участвует."""
    code, out = ask(base_args(fx_store_path), capsys)

    assert len(captured) == 1
    assert captured[0]["use_synthesis"] is False
    assert captured[0]["use_rag_fusion"] is False
    assert captured[0]["llm_settings"] is None
    assert "Сформулировано моделью" not in out
    assert code in (0, 1)


def test_флаг_synthesis_включает_модель(
        captured, fx_store_path, with_key, capsys, monkeypatch):
    """Пункт 2: --synthesis передаёт настройки в build_answer."""
    monkeypatch.setattr(rag_fusion, "formulate_answer",
                        lambda *a, **k: "Ответ модели по листам.")

    ask(base_args(fx_store_path, "--synthesis"), capsys)

    assert len(captured) == 1
    assert captured[0]["use_synthesis"] is True
    assert captured[0]["llm_settings"] is not None
    assert captured[0]["llm_settings"].api_key == "test-key"


def test_флаг_rag_fusion_включает_расширение_поиска(
        captured, fx_store_path, with_key, capsys, monkeypatch):
    """Пункт 2: --rag-fusion включает LLM-расширение поиска."""
    monkeypatch.setattr(rag_fusion, "formulate_answer",
                        lambda *a, **k: "Ответ модели.")

    ask(base_args(fx_store_path, "--rag-fusion"), capsys)

    assert captured[0]["use_rag_fusion"] is True
    assert captured[0]["llm_settings"] is not None


def test_no_llm_гасит_флаги_при_заданном_ключе(
        captured, fx_store_path, with_key, capsys):
    """Пункт 3: --no-llm сильнее --synthesis и --rag-fusion."""
    ask(base_args(fx_store_path, "--synthesis", "--rag-fusion", "--no-llm"),
        capsys)

    assert captured[0]["use_synthesis"] is False
    assert captured[0]["use_rag_fusion"] is False
    assert captured[0]["llm_settings"] is None


def test_без_ключа_экстрактивный_ответ_и_уведомление(
        captured, fx_store_path, no_key, capsys):
    """Пункт 4: ключа нет — обычный ответ плюс честное уведомление."""
    code, out = ask(base_args(fx_store_path, "--synthesis"), capsys)

    # Флаг просили, но включать нечего: build_answer получает False.
    assert captured[0]["use_synthesis"] is False
    assert captured[0]["llm_settings"] is None
    assert "не задан" in out
    assert code in (0, 1)


def test_сбой_модели_не_меняет_ответ_и_код(
        captured, fx_store_path, with_key, capsys, monkeypatch):
    """Пункт 4: сбой вызова модели — уведомление, но код прежний."""
    monkeypatch.setattr(rag_fusion, "formulate_answer", lambda *a, **k: None)
    monkeypatch.setattr(rag_fusion, "last_rejection", lambda: "")

    flag_code, _ = ask(base_args(fx_store_path, "--synthesis"), capsys)
    plain_code, _ = ask(base_args(fx_store_path), capsys)

    assert flag_code == plain_code


def test_код_отказа_прежний_при_включённой_модели(
        fx_store_path, with_key, capsys, monkeypatch):
    """Пункт 4: модель не превращает отказ в ответ, код 1 остаётся."""
    def fake_build_answer(store, question, aircraft_type=None, answerer=None,
                          min_score=0.35, use_rag_fusion=False,
                          use_synthesis=False, llm_settings=None,
                          search_mode=None, engine=None):
        return Answer(question=question, claims=[], fragments=[],
                      refusal=True, reason="нет подтверждений в документах")

    monkeypatch.setattr(cli_module, "build_answer", fake_build_answer)

    code, out = ask(base_args(fx_store_path, "--synthesis"), capsys)

    assert code == 1
    assert "Отказ" in out


def test_вывод_модели_печатается_отдельным_блоком(
        captured, fx_store_path, with_key, capsys, monkeypatch):
    """Пункт 4: формулировка идёт перед цитатами и подписана."""
    monkeypatch.setattr(rag_fusion, "formulate_answer",
                        lambda *a, **k: "Ответ модели по листам.")

    code, out = ask(base_args(fx_store_path, "--synthesis"), capsys)

    assert "Сформулировано моделью" in out
    assert "Ответ модели по листам." in out
    # Блок вывода стоит выше блока доказательств.
    assert out.index("Сформулировано моделью") < out.index("Доказательства")


def test_без_флага_блока_модели_нет(captured, fx_store_path, no_key, capsys):
    """Пункт 1: без флага блока формулировки нет вовсе."""
    _, out = ask(base_args(fx_store_path), capsys)

    assert "Сформулировано моделью" not in out


def test_сбой_вызова_модели_даёт_уведомление_и_прежний_код(
        captured, fx_store_path, with_key, capsys, monkeypatch):
    """Пункт 4: падение вызова внутри ask — уведомление, код прежний."""
    def boom(*args, **kwargs):
        raise RuntimeError("сеть недоступна")

    monkeypatch.setattr(rag_fusion, "formulate_answer", boom)
    monkeypatch.setattr(rag_fusion, "last_rejection", lambda: "")

    flag_code, out = ask(base_args(fx_store_path, "--synthesis"), capsys)
    plain_code, _ = ask(base_args(fx_store_path), capsys)

    assert flag_code == plain_code
    assert "не ответила" in out


def test_сбой_синтеза_откатывается_к_ответу_правил(
        fx_store_path, with_key, capsys, monkeypatch):
    """Пункт 4: сбой синтеза claims не отменяет найденные листы.

    Инцидент замера К73: веб-типовой путь давал «Отказ: LLM недоступен:
    LLM API вернул пустой ответ» и терял все 10 найденных фрагментов.
    Правила решили «ответ», модель — вспомогательный слой: при сбое
    синтеза ответ строится без него, код прежний.
    """
    def fake_build_answer(store, question, aircraft_type=None, answerer=None,
                          min_score=0.35, use_rag_fusion=False,
                          use_synthesis=False, llm_settings=None,
                          search_mode=None, engine=None):
        if use_synthesis:
            return Answer(question=question, claims=[], fragments=[],
                          refusal=True,
                          reason="LLM недоступен: LLM API вернул пустой ответ")
        return Answer(question=question,
                      claims=[Claim(text="радиомаяк ПАРМ-406А", evidence=[0])],
                      fragments=[Fragment(document="РТЭ кн.1.pdf", page=47,
                                          system_code="023.00.00",
                                          subsystem_code="023.11.30",
                                          snippet="радиомаяк ПАРМ-406А",
                                          char_start=0, char_end=18,
                                          score=1.0, kind="page")])

    monkeypatch.setattr(cli_module, "build_answer", fake_build_answer)
    calls: list[bool] = []

    def spy(*args, **kwargs):
        calls.append(bool(kwargs.get("use_synthesis")))
        return fake_build_answer(*args, **kwargs)

    monkeypatch.setattr(cli_module, "build_answer", spy)

    code, out = ask(base_args(fx_store_path, "--synthesis"), capsys)

    assert calls == [True, False]      # повтор без синтеза
    assert "Отказ" not in out          # ответ правил сохранён
    assert "радиомаяк ПАРМ-406А" in out
    assert code in (0, 1)


def test_json_получает_поле_формулировки(
        fx_store_path, with_key, capsys, monkeypatch):
    """Пункт 4: в --json вывод модели — отдельное аддитивное поле."""
    import json

    monkeypatch.setattr(rag_fusion, "formulate_answer",
                        lambda *a, **k: "Ответ модели по листам.")
    # Обычный путь: build_answer находит ответ (как без модели).
    plain = Answer(question="радиомаяк ПАРМ-406А",
                   claims=[Claim(text="радиомаяк ПАРМ-406А", evidence=[0])],
                   fragments=[Fragment(document="РТЭ кн.1.pdf", page=47,
                                       system_code="023.00.00",
                                       subsystem_code="023.11.30",
                                       snippet="радиомаяк ПАРМ-406А",
                                       char_start=0, char_end=18,
                                       score=1.0, kind="page")])

    def fake_build_answer(store, question, aircraft_type=None, answerer=None,
                          min_score=0.35, use_rag_fusion=False,
                          use_synthesis=False, llm_settings=None,
                          search_mode=None, engine=None):
        # Синтез claims на фикстуре отказал бы — берём ответ правил.
        return plain

    monkeypatch.setattr(cli_module, "build_answer", fake_build_answer)

    _, out = ask(base_args(fx_store_path, "--synthesis", "--json"), capsys)

    payload = json.loads(out[out.index("{"):])
    assert payload["formulation"]["text"] == "Ответ модели по листам."
    assert payload["formulation"]["model"] == "test-model"
    # Цитаты остались дословными и проверенными (не текст модели).
    assert payload["claims"][0]["text"] == "радиомаяк ПАРМ-406А"
