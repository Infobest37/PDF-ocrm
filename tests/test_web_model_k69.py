# -*- coding: utf-8 -*-
"""К-69: повтор на HTTP 503 и проверка вывода по тексту листов.

Задание карточки К69, пункты 1–3:

1. ``_call_llm`` при 503 делает до двух дополнительных попыток (паузы
   3 с и 8 с; заголовок ``Retry-After`` главнее). После третьего сбоя —
   ``RuntimeError``, как раньше.
2. ``formulate_answer`` отбрасывает формулировку (возвращает ``None``),
   если хотя бы одно число с единицей или обозначение из неё не найдено
   в тексте листов пула (инвариант .clinerules §1 п.8).
3. Веб различает «модель не ответила» и «вывод не прошёл проверку».
"""

from __future__ import annotations

import io
import sys
from pathlib import Path
from urllib.error import HTTPError

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from conftest import FX_DOCUMENT, FX_TEXT_47, populate  # noqa: E402
from pdfgraph.answer import Answer, Claim  # noqa: E402
from pdfgraph.gui.settings import LLMSettings  # noqa: E402
from pdfgraph.query import Fragment  # noqa: E402
from pdfgraph.store import Store  # noqa: E402
import pdfgraph.rag_fusion as rag_fusion  # noqa: E402

from pdfgraph.web.app import create_app  # noqa: E402

#: Признак новой причины отсутствия вывода (п.3 карточки).
CHECK_NOTICE = "не прошёл проверку"
#: Признак прежней причины (К-63) — не должен смешиваться с новой.
CALL_NOTICE = "не ответила"


def http_503() -> HTTPError:
    """HTTP 503 без заголовка Retry-After."""
    return HTTPError("https://ml.km00.ru:8443/v1/chat/completions", 503,
                     "Service Unavailable", {}, io.BytesIO(b""))


def settings() -> LLMSettings:
    return LLMSettings(base_url="https://ml.km00.ru:8443/v1",
                       api_key="test-key", model="test-model",
                       temperature=0.0, max_tokens=1200)


def ok_body(text: str) -> dict:
    return {"choices": [{"message": {"content": text},
                         "finish_reason": "stop"}]}


def call_with(monkeypatch, replies: list) -> tuple[str | None, list[float]]:
    """Вызвать ``_call_llm`` с заданной серией ответов; вернуть паузы."""
    sleep_calls: list[float] = []
    monkeypatch.setattr(rag_fusion.time, "sleep", sleep_calls.append)
    queue = list(replies)

    def fake_post(url, payload, headers, timeout=None):
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(rag_fusion, "_post_json", fake_post)
    try:
        text = rag_fusion._call_llm(settings(),
                                    [{"role": "user", "content": "вопрос"}])
    except RuntimeError as exc:
        return str(exc), sleep_calls
    return text, sleep_calls


def make_store(tmp_path):
    store_path = tmp_path / "graph.db"
    store = Store(str(store_path))
    populate(store)
    store.close()
    return str(store_path)


def make_answer() -> Answer:
    fragment = Fragment(document=FX_DOCUMENT, page=47,
                        system_code="023.00.00", subsystem_code="023.11.30",
                        snippet=FX_TEXT_47, char_start=0,
                        char_end=len(FX_TEXT_47), score=1.0, kind="text")
    return Answer(question="вопрос",
                  claims=[Claim(text=FX_TEXT_47, evidence=[0])],
                  fragments=[fragment])


def ask_payload(tmp_path, ask_fn) -> dict:
    from fastapi.testclient import TestClient

    client = TestClient(create_app(make_store(tmp_path), ask_fn=ask_fn))
    response = client.post("/api/ask", json={"question": "вопрос"})
    assert response.status_code == 200
    return response.json()


def web_settings() -> rag_fusion.WebModelSettings:
    return rag_fusion.WebModelSettings(base_url="https://ml.km00.ru:8443/v1",
                                       api_key="test-key",
                                       model="test-model")


# --- 1. Повтор на 503 -------------------------------------------------------

def test_503_twice_then_success(monkeypatch):
    """Два 503 подряд → третья попытка удалась, паузы 3 с и 8 с."""
    text, pauses = call_with(monkeypatch, [http_503(), http_503(),
                                           ok_body("готовый ответ")])
    assert text == "готовый ответ"
    assert pauses == [3.0, 8.0]


def test_503_three_times_gives_up(monkeypatch):
    """Три 503 подряд → RuntimeError, обычный показ у веба."""
    error, pauses = call_with(monkeypatch, [http_503(), http_503(),
                                            http_503()])
    assert error is not None and "503" in error
    assert pauses == [3.0, 8.0]


def test_503_retry_after_header_wins(monkeypatch):
    """Заголовок Retry-After главнее плановой паузы."""
    error = HTTPError("https://ml.km00.ru:8443/v1/chat/completions", 503,
                      "Service Unavailable", {"Retry-After": "1"},
                      io.BytesIO(b""))
    text, pauses = call_with(monkeypatch, [error, ok_body("ответ")])
    assert text == "ответ"
    assert pauses == [1.0]


def test_429_retry_kept(monkeypatch):
    """Повтор 429 не сломан: пауза по Retry-After, затем успех."""
    error = HTTPError("https://ml.km00.ru:8443/v1/chat/completions", 429,
                      "Too Many Requests", {"Retry-After": "2"},
                      io.BytesIO(b""))
    text, pauses = call_with(monkeypatch, [error, ok_body("ответ")])
    assert text == "ответ"
    assert pauses == [2.0]


# --- 2. Проверка вывода по тексту листов ------------------------------------

def formulate(monkeypatch, prose: str) -> str | None:
    """Прогнать ``formulate_answer`` на листе-фикстуре с заданным ответом."""
    monkeypatch.setattr(rag_fusion, "_call_llm",
                        lambda settings, messages: prose)
    store = Store(":memory:")
    populate(store)
    answer = make_answer()
    try:
        return rag_fusion.formulate_answer(store, "вопрос", answer.fragments,
                                           settings=web_settings())
    finally:
        store.close()


def test_number_absent_from_sheets_rejected(monkeypatch):
    """Число с единицей, которого нет на листе, — вывод отброшен."""
    prose = ("Давление в гидросистеме должно быть 4,8 кгс/см² "
             "по указанию «давление в гидросистеме».")
    assert formulate(monkeypatch, prose) is None


def test_designation_absent_from_sheets_rejected(monkeypatch):
    """Обозначение, которого нет на листе, — вывод отброшен."""
    prose = ("Проверьте блок ДУС-99 перед вылетом, как сказано в "
             "«проверьте блок перед вылетом».")
    assert formulate(monkeypatch, prose) is None


def test_number_present_on_sheet_kept(monkeypatch):
    """Число, которое есть на листе, вывод не отбрасывает."""
    prose = "На листе указано «" + FX_TEXT_47[:40] + "»."
    result = formulate(monkeypatch, prose)
    assert result


def test_page_reference_is_not_a_value(monkeypatch):
    """Ссылка «лист 47» — указатель на проверенный лист, а не факт (К-61)."""
    prose = ("Аварийный радиомаяк ПАРМ-406А "
             "(РТЭ кн.1, лист 47).")
    result = formulate(monkeypatch, prose)
    assert result


# --- 2б. Доработка после попытки 1: единицы, ссылки, двойники ---------------
#
# Живой замер 01.12.2026 (10/10 выводов отбракованы): извлекатель принимал
# за значение любое слово после числа («1 кн», «1 для»), обломки ссылок
# («00.5700 РЭ», «12.2024», «-04») и даты, а обозначения сверял подстрокой,
# поэтому «ТВ3-117» не находился на листе с «ТВЗ-117» (OCR-двойник).


def test_reference_fragments_are_not_values(monkeypatch):
    """Дата изменения, код книги и «лист 47» — ссылки, вывод не отбрасывают."""
    prose = ("Радиомаяк ПАРМ-406А описан в «Аварийный переносной радиомаяк "
             "ПАРМ-406А» (изм. от 13.12.2024), 078.00.5700 РЭ кн.1, "
             "лист 47.")
    result = formulate(monkeypatch, prose)
    assert result
    assert CHECK_NOTICE not in result


def test_number_without_unit_is_not_a_value(monkeypatch):
    """Число без единицы из белого списка — не значение («1 для»)."""
    prose = ("Для проверки переносного радиомаяка ПАРМ-406А на вертолёте "
             "выполните 2 описан в листе 47 порядок действий.")
    result = formulate(monkeypatch, prose)
    assert result


def test_number_with_whitelisted_unit_rejected(monkeypatch):
    """«4,8 кгс/см²» на листе-фикстуре нет — вывод отбрасывается."""
    prose = "Давление в гидросистеме должно быть 4,8 кгс/см²."
    assert formulate(monkeypatch, prose) is None


def test_designation_with_ocr_twin_confirmed(monkeypatch):
    """«ТВ3-117» подтверждается листом, где OCR записал «ТВЗ-117»."""
    from pdfgraph.verify import find_unverified_values

    page = "На двигателе установлен ТВЗ-117 (серия 2)."
    assert find_unverified_values("Проверьте двигатель ТВ3-117.", [page]) == []


def test_designation_with_ocr_twin_on_sheet_keeps_prose(monkeypatch):
    """Двойник З↔3 работает и в formulate_answer: вывод показан."""
    monkeypatch.setattr(rag_fusion, "web_model_settings",
                        lambda: web_settings())
    monkeypatch.setattr(rag_fusion, "_call_llm",
                        lambda settings, messages:
                        "На листе указан двигатель ТВ3-117.")

    class TwinStore:
        """Store-двойник: текст листа с OCR-двойником «ТВЗ-117»."""

        def page_text(self, document, page):
            return "На двигателе установлен ТВЗ-117 (серия 2)."

    fragment = Fragment(document="РТЭ кн.1.pdf", page=47,
                        system_code="023.00.00", subsystem_code="023.11.30",
                        snippet="", char_start=0, char_end=0, score=1.0,
                        kind="text")
    result = rag_fusion.formulate_answer(TwinStore(), "вопрос", [fragment],
                                         settings=web_settings())
    assert result and "ТВ3-117" in result


def test_document_code_is_not_a_value(monkeypatch):
    """«Д-1594» («Доп. к РТЭ Д-1594 кн.1») — код документа, не значение.

    Живое использование 02.12.2026: вопрос «для чего нужен ИД-8» —
    вывод отбракован с values=Д-1594, хотя вывод стоял на листе.
    Обозначение с листа-фикстуры (ПАРМ-406А) подтверждается, код
    документа ссылкой не считается и вывод не отбраковывает.
    """
    prose = ("Аварийный переносной радиомаяк ПАРМ-406А ставят на вертолёт "
             "(Доп. к РТЭ Д-1594 кн.1, лист 47).")
    result = formulate(monkeypatch, prose)
    assert result
    assert CHECK_NOTICE not in result
    assert CHECK_NOTICE not in result


def test_document_code_variants_are_not_values(monkeypatch):
    """Хвосты кода документа: «кн. 1», «ч. 2», «-04» — часть ссылки."""
    from pdfgraph.verify import find_unverified_values

    page = "Датчик ИД-8 устанавливается на двигатель."
    for prose in ("Требование по Д-1697 кн. 1 ч. 2, см. лист 121.",
                  "См. Доп. к РТЭ Д-1594-04.",
                  "По Д-1594-04 и Д-1697 кн.1 вывод про ИД-8."):
        assert find_unverified_values(prose, [page, "121"]) == [], prose


def test_designator_absent_still_rejected(monkeypatch):
    """Обозначение агрегата («ДУС-99») по-прежнему отбраковывает вывод."""
    prose = "Проверьте блок ДУС-99 перед вылетом."
    assert formulate(monkeypatch, prose) is None


# --- 3. Честное уведомление в вебе ------------------------------------------

def test_web_notice_for_unverified_number(tmp_path, monkeypatch):
    """Веб говорит «вывод не прошёл проверку» и показывает обычный ответ."""
    monkeypatch.setenv("PDFGRAPH_WEB_MODEL_KEY", "test-key")
    monkeypatch.setattr(rag_fusion, "_call_llm",
                        lambda settings, messages:
                        "Давление должно быть 4,8 кгс/см², см. лист.")
    payload = ask_payload(tmp_path, lambda *a: make_answer())
    assert payload["claims"][0]["text"] == FX_TEXT_47
    last = payload["claims"][-1]["text"]
    assert CHECK_NOTICE in last
    assert CALL_NOTICE not in last
    assert payload["citations"][0]["ok"] is True


def test_web_notice_for_call_failure_unchanged(tmp_path, monkeypatch):
    """Сбой вызова модели по-прежнему даёт прежнее уведомление (К-63)."""
    monkeypatch.setenv("PDFGRAPH_WEB_MODEL_KEY", "test-key")

    def broken(settings, messages):
        raise RuntimeError("сервер недоступен")

    monkeypatch.setattr(rag_fusion, "_call_llm", broken)
    payload = ask_payload(tmp_path, lambda *a: make_answer())
    last = payload["claims"][-1]["text"]
    assert CALL_NOTICE in last
    assert CHECK_NOTICE not in last


# --- 5. Отказ правил: модель не вызывается -----------------------------------

def test_refusal_does_not_call_model(tmp_path, monkeypatch):
    """Отказ правил — модель не вызывается вовсе (§1 п.8)."""
    monkeypatch.setenv("PDFGRAPH_WEB_MODEL_KEY", "test-key")
    called: list[int] = []

    def spy(settings, messages):
        called.append(1)
        return "текст"

    monkeypatch.setattr(rag_fusion, "_call_llm", spy)

    def refused(store, question, aircraft_type):
        return Answer(question=question, claims=[], fragments=[],
                      refusal=True, reason="нет в корпусе")

    payload = ask_payload(tmp_path, refused)
    assert called == []
    assert payload["claims"] == []
