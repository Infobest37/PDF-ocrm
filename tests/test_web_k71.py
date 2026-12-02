# -*- coding: utf-8 -*-
"""К-71: на объяснительных вопросах вывод модели теряется при показе.

Дефект отображения (02.12.2026, замер по коду и живому API):
- вопрос «для чего нужен …» ловится объяснительным маркером
  (`pdfgraph/humanize.py:656`), сервер кладёт показ `value_display`;
- `pdfgraph/web/static/app.js:202` при непустом `value_display` рисует
  только карточку листа и делает `return` — блоки `claims`, в которых
  лежит формулировка модели (`pdfgraph/web/app.py:403-406`), не печатаются;
- в обычной ветке (`app.js:239`) они печатаются, поэтому дефект виден
  только на вопросах «для чего/что такое/назначение».

Контракт К-61/К-69: вывод модели идёт первым блоком показа вместе с
дословными цитатами и ссылкой на лист (`.clinerules` §1 п.8); правила
и проверка цитат при этом не меняются — теряется только показ.

Тесты исполняют `renderAnswer` из `app.js` в `node:vm` с минимальным
документом: проверяется то, что видит инженер в браузере, а не текст
исходника.
"""

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

APP_JS = REPO_ROOT / "pdfgraph" / "web" / "static" / "app.js"

#: Заглушка DOM: узлы-объекты с textContent и children — достаточно, чтобы
#: собрать текст сообщения так, как его увидит человек.
_DOM_STUB = """
function makeNode(tag) {
  return {
    tag,
    className: "",
    textContent: "",
    href: "",
    target: "",
    hidden: false,
    title: "",
    style: {},
    children: [],
    append(...items) {
      for (const item of items) {
        this.children.push(
          typeof item === "string" ? { textContent: item, children: [] } : item);
      }
    },
    appendChild(item) { this.children.push(item); },
    replaceChildren(...items) { this.children = items; },
    setAttribute() {},
    addEventListener() {},
    querySelector() { return null; },
  };
}

const document = {
  getElementById() { return makeNode("div"); },
  createElement(tag) { return makeNode(tag); },
  querySelector() { return null; },
};

const window = { open() {} };
const pdfjsLib = { getDocument() { throw new Error("pdf not available"); } };

function textOf(node) {
  if (!node) return "";
  let text = node.textContent || "";
  for (const child of node.children || []) text += textOf(child) + "\\n";
  return text;
}
"""

_RUN_TEMPLATE = """
const payload = __PAYLOAD__;
const message = document.createElement("div");
renderAnswer(message, payload);
result = textOf(message);
"""

#: Текст формулировки, который сервер отдаёт первым элементом `claims`
#: (`pdfgraph/web/app.py:404`: «Сформулировано моделью (…) — проверьте по
#: цитатам ниже.» + текст модели).
MODEL_BLOCK = (
    "Сформулировано моделью (deepseek-v4.1-flash:1017) — проверьте по "
    "цитатам ниже.\nИД-8 — это индукционный датчик давления масла, "
    "входящий в состав ЭМИ-3РИ.")



def _node() -> str | None:
    """Путь к Node.js или None (тест тогда пропускается)."""
    return shutil.which("node")


def _render(payload: dict) -> str:
    """Прогнать ``renderAnswer`` из app.js и вернуть текст сообщения."""
    node = _node()
    assert node, "node не найден — тест К-71 требует Node.js"
    script = (
        _DOM_STUB
        + APP_JS.read_text(encoding="utf-8")
        + _RUN_TEMPLATE.replace("__PAYLOAD__",
                                json.dumps(payload, ensure_ascii=False))
    )
    harness = textwrap.dedent(
        """
        const vm = require("node:vm");
        const script = __SCRIPT__;
        const sandbox = { console };
        vm.createContext(sandbox);
        vm.runInContext(script, sandbox);
        process.stdout.write(sandbox.result || "");
        """).replace("__SCRIPT__", json.dumps(script, ensure_ascii=False))
    completed = subprocess.run(
        [node, "-"], input=harness, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
        env={"SystemRoot": os.environ.get("SystemRoot", "")}, check=False)
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


def _explain_payload(**overrides) -> dict:
    """Ответ на объяснительный вопрос — форма как у живого `/api/ask`.

    ``claims[0]`` — формулировка модели, дальше сырые подписи листов
    (заголовок РТЭ, текст техкарты); на экран должен попасть только
    первый блок.
    """
    payload = {
        "status": "answer",
        "exit_code": 0,
        "claims": [
            {"text": MODEL_BLOCK},
            {"text": "ПРИБОРЫ КОНТРОЛЯ - ОПИСАНИЕ И РАБОТА 1. Общие сведения "
                     "Для измерения давления и температуры масла в "
                     "двигателях ТВ3-117ВМ на вертолете установлены ..."},
            {"text": "Ми-8МТВ-1 РУКОВОДСТВО ПО ТЕХНИЧЕСКОЙ ЭКСПЛУАТАЦИИ "
                     "079.30.00 Стр. 207/208"},
        ],
        "citations": [],
        "neighbors": [],
        "techcard": [],
        "techcard_missing": [],
        "options": [],
        "value_display": {
            "items": ["ЭМИ-3РИ включает в себя индукционный датчик ИД-8."],
            "note": "",
            "source": "Источник: РТЭ Ми-8МТВ-1 кн. 4, лист 382",
            "source_url": "/doc/RTYE.pdf/page/382",
            "quote": "Индикатор ЭМИ-3РИ включает в себя: указатель УИ3-3; "
                     "индукционный датчик ИД-8.",
            "page_mark": "1/2",
        },
    }
    payload.update(overrides)
    return payload


def test_model_block_is_rendered_with_value_display():
    """К-71: объяснительный вопрос — вывод модели виден вместе с листом.

    До правки ``renderAnswer`` уходит в ветку ``value_display`` и делает
    ``return``, поэтому блока «Сформулировано моделью» в сообщении нет.
    """
    text = _render(_explain_payload())
    assert "Сформулировано моделью" in text, (
        "вывод модели не показан: ветка value_display не печатает claims")
    assert "ЭМИ-3РИ" in text, "пункты показа листа пропали"
    assert "лист 382" in text, "ссылка на лист пропала"


def test_model_block_stays_above_the_sheet_card():
    """К-71: вывод модели идёт первым блоком, карточка листа — под ним."""
    text = _render(_explain_payload())
    assert text.index("Сформулировано моделью") < text.index("ЭМИ-3РИ"), (
        "вывод модели напечатан ниже карточки листа")


def test_plain_answer_keeps_model_block():
    """К-71: обычный вопрос (без ``value_display``) не меняется."""
    text = _render(_explain_payload(value_display=None))
    assert "Сформулировано моделью" in text


def test_raw_sheet_claims_are_not_printed():
    """К-71: сырые подписи листов (``claims[1:]``) на экран не выводятся.

    Живой ответ на «Для чего нужен ИД-8» присылает 4 вывода: первый —
    формулировка модели, остальные — заголовок РТЭ, текст техкарты и
    строка содержания. На экране они дублировали бы карточку листа и
    цитаты ниже, а текст модели терялся в середине списка.
    """
    for payload in (_explain_payload(), _explain_payload(value_display=None)):
        text = _render(payload)
        assert "ПРИБОРЫ КОНТРОЛЯ" not in text, "сырая подпись листа на экране"
        assert "079.30.00 Стр. 207/208" not in text, "текст техкарты на экране"


def test_no_model_block_when_server_did_not_send_it():
    """К-71: без формулировки модели (сбой вызова) лишних блоков нет."""
    text = _render(_explain_payload(claims=[]))
    assert "Сформулировано моделью" not in text
    assert "ЭМИ-3РИ" in text, "карточка листа должна остаться"


@pytest.mark.skipif(_node() is None, reason="node не установлен")
def test_app_js_syntax_is_valid():
    """К-71: ``node --check`` на правленом app.js."""
    completed = subprocess.run([_node(), "--check", str(APP_JS)],
                                capture_output=True, text=True, check=False)
    assert completed.returncode == 0, completed.stderr
