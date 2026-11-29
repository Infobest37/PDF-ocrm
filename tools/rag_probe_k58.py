#!/usr/bin/env python
"""К-58: RAG-пробник — внешняя модель поверх проверенных листов.

Для каждого вопроса: штатный ``build_answer`` находит листы (поиск не
меняется), текст топ-листов уходит внешней модели (OpenAI-совместимый
API), модель отвечает как инженер с дословными цитатами в «…», а
:func:`quote_in_text` машинно проверяет каждую цитату по тексту листа.
Рядом в отчёт кладётся нынешний ответ программы — для сравнения глазами.

Запуск (база — только копия!):

    set PDFGRAPH_RAG_KEY=sk-...
    venv\\Scripts\\python.exe tools\\rag_probe_k58.py --db %TEMP%\\K58\\graph.db \
        --out reports\\rag_probe_k58.md

Программа не меняется; ключ в код не вшивается (переменная окружения).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pdfgraph.answer import build_answer  # noqa: E402
from pdfgraph.store import Store  # noqa: E402
from pdfgraph.verify import all_verified, verify_citations  # noqa: E402
from pdfprepare.normalize import normalize_for_search  # noqa: E402

#: Модели сервера ml.km00.ru (проверены GET /v1/models 29.11.2026).
DEFAULT_MODELS = ("deepseek-v4.1-flash:1017", "glm-5.3-flash")
DEFAULT_BASE_URL = "https://ml.km00.ru:8443/v1"

#: Живые вопросы владельца из веб-сессии (карточки К54/К55) + параметр.
DEFAULT_QUESTIONS = (
    "Зачем нужен 2ИА6",
    "Чем измеряется температура газов перед турбиной?",
    "Для чего нужен БСПК",
    "Что входит в расходный бак?",
    "Не работает обогрев стекла",
    "Работа БСПК",
    "Для чего предназначен ИМ-3А",
    "Максимально допустимая температура газов перед турбиной при запуске",
)

SYSTEM_PROMPT = (
    "Ты — инженер по технической эксплуатации вертолёта Ми-8МТВ. "
    "Отвечай на вопрос ТОЛЬКО по приведённым ниже выдержкам из документации. "
    "Дай короткий чёткий ответ по существу вопроса (2–6 предложений). "
    "Каждое ключевое утверждение подкрепляй дословной цитатой из выдержки "
    "в кавычках «...» и указывай источник в скобках: (документ, лист N). "
    "Если в выдержках ответа нет — честно напиши "
    "«В предоставленных листах ответа нет», ничего не выдумывай."
)

_QUOTE_RE = re.compile(r"«([^»]+)»|\"([^\"]{3,})\"")
_SQUASH_RE = re.compile(r"[\s\-–—]+")


def extract_quotes(text: str) -> list[str]:
    """Дословные цитаты модели: в «ёлочках» или \"лапках\", непустые."""
    quotes = []
    for match in _QUOTE_RE.finditer(text):
        quote = (match.group(1) or match.group(2) or "").strip()
        if quote:
            quotes.append(quote)
    return quotes


def _squash(text: str) -> str:
    """Нормализация для сравнения: ё→е, нижний регистр, без пробелов и
    дефисов — OCR-перенос «сиг- нал» слипается в «сигнал»."""
    return _SQUASH_RE.sub("", normalize_for_search(text))


def quote_in_text(quote: str, page_text: str) -> bool:
    """Цитата дословно (после нормализации) содержится в тексте листа."""
    if len(quote.strip()) < 3 or not page_text:
        return False
    return _squash(quote) in _squash(page_text)


def build_context(store: Store, fragments: list,
                  max_pages: int = 4, max_chars: int = 3500) -> list[dict]:
    """Тексты топ-листов выдачи для контекста модели (без дублей)."""
    seen: set[tuple[str, int]] = set()
    pages: list[dict] = []
    for fragment in fragments:
        key = (fragment.document, fragment.page)
        if key in seen:
            continue
        seen.add(key)
        text = store.page_text(fragment.document, fragment.page)
        if not text.strip():
            continue
        pages.append({"document": fragment.document, "page": fragment.page,
                      "text": text[:max_chars]})
        if len(pages) >= max_pages:
            break
    return pages


def call_model(base_url: str, key: str, model: str, messages: list[dict],
               max_tokens: int = 2500, timeout: float = 180.0):
    """Один вызов chat/completions; возвращает (текст, usage, секунды)."""
    payload = json.dumps({
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.2,
    }).encode("utf-8")
    request = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions", data=payload,
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": "application/json"})
    started = time.monotonic()
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read().decode("utf-8"))
    elapsed = time.monotonic() - started
    message = data["choices"][0]["message"]
    return message.get("content") or "", data.get("usage", {}), elapsed


def render_current(answer, verified: bool) -> str:
    """Краткий текст нынешнего ответа программы для колонки сравнения."""
    if answer.refusal:
        return f"ОТКАЗ: {answer.reason}"
    if answer.clarification:
        return f"УТОЧНЕНИЕ: {answer.reason}"
    if answer.engine_choice:
        return "ВЫБОР КНИГИ ДВИГАТЕЛЯ (ответ не давался)"
    parts = []
    for claim in answer.claims[:2]:
        parts.append((claim.answer_text or claim.text).strip()[:600])
    status = "цитаты подтверждены" if verified else "цитаты НЕ подтверждены"
    return "\n\n".join(parts) + f"\n\n({status})"


def probe_question(store: Store, question: str, base_url: str, key: str,
                   models: tuple[str, ...]) -> dict:
    """Один вопрос: нынешний ответ + ответ каждой модели с проверкой."""
    answer = build_answer(store, question)
    checks = verify_citations(answer, store)
    verified = all_verified(checks) and not answer.refusal
    pages = build_context(store, answer.fragments)
    record = {
        "question": question,
        "current": render_current(answer, verified),
        "sources": [(f.document, f.page) for f in answer.fragments[:5]],
        "pages_in_context": len(pages),
        "models": {},
    }
    if not pages:
        return record
    excerpts = "\n\n".join(
        f"--- Выдержка {i + 1}: {p['document']}, лист {p['page']} ---\n{p['text']}"
        for i, p in enumerate(pages))
    user = f"Вопрос: {question}\n\nВыдержки из документации:\n{excerpts}"
    pool = "\n".join(p["text"] for p in pages)
    for model in models:
        try:
            text, usage, elapsed = call_model(
                base_url, key, model,
                [{"role": "system", "content": SYSTEM_PROMPT},
                 {"role": "user", "content": user}])
        except Exception as exc:  # сеть/сервер — фиксируем, не падаем
            record["models"][model] = {"error": f"{type(exc).__name__}: {exc}"}
            continue
        quotes = extract_quotes(text)
        found = sum(1 for q in quotes if quote_in_text(q, pool))
        record["models"][model] = {
            "answer": text,
            "quotes": len(quotes),
            "quotes_verified": found,
            "seconds": round(elapsed, 1),
            "tokens": usage.get("total_tokens", 0),
        }
    return record


def render_report(records: list[dict], models: tuple[str, ...]) -> str:
    """Markdown-отчёт: сводка по моделям + разбор каждого вопроса."""
    lines = ["# К-58: RAG-пробник — внешняя модель поверх проверенных листов",
             "", "## Сводка", "",
             "| Модель | Ответов | Цитат проверено | Ср. время, с |", "|---|---|---|---|"]
    for model in models:
        done = [r["models"][model] for r in records
                if model in r["models"] and "answer" in r["models"][model]]
        quotes = sum(m["quotes"] for m in done)
        found = sum(m["quotes_verified"] for m in done)
        avg = round(sum(m["seconds"] for m in done) / len(done), 1) if done else 0
        ratio = f"{found}/{quotes}" if quotes else "0/0"
        lines.append(f"| {model} | {len(done)} | {ratio} | {avg} |")
    lines.append("")
    for record in records:
        lines += [f"## Вопрос: {record['question']}", "",
                  "**Нынешний ответ программы:**", "",
                  record["current"], "",
                  "**Источники выдачи:** " + "; ".join(
                      f"{doc} л.{page}" for doc, page in record["sources"]),
                  f"(листов в контексте модели: {record['pages_in_context']})",
                  ""]
        for model in models:
            result = record["models"].get(model)
            lines.append(f"### {model}")
            lines.append("")
            if result is None:
                lines.append("*(нет контекста — поиск ничего не нашёл)*")
            elif "error" in result:
                lines.append(f"*(ошибка вызова: {result['error']})*")
            else:
                lines.append(result["answer"])
                lines.append("")
                lines.append(
                    f"*(цитат: {result['quotes']}, дословно в листах: "
                    f"{result['quotes_verified']}; {result['seconds']} с; "
                    f"{result['tokens']} токенов)*")
            lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="путь к КОПИИ graph.db")
    parser.add_argument("--out", default="reports/rag_probe_k58.md")
    parser.add_argument("--models", default=",".join(DEFAULT_MODELS))
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--key-env", default="PDFGRAPH_RAG_KEY")
    parser.add_argument("--questions-file",
                        help="UTF-8, один вопрос на строку; иначе встроенные")
    args = parser.parse_args()

    key = os.environ.get(args.key_env, "").strip()
    if not key:
        print(f"нет ключа: задайте переменную {args.key_env}", file=sys.stderr)
        return 2
    if Path(args.db).resolve().name == "graph.db" and \
            Path(args.db).resolve().parent == Path.cwd():
        print("отказ: боевую graph.db не трогаем, укажите копию",
              file=sys.stderr)
        return 2

    models = tuple(m.strip() for m in args.models.split(",") if m.strip())
    if args.questions_file:
        questions = [line.strip() for line in
                     Path(args.questions_file).read_text(encoding="utf-8")
                     .splitlines() if line.strip()]
    else:
        questions = list(DEFAULT_QUESTIONS)

    store = Store(args.db)
    records = []
    try:
        for i, question in enumerate(questions, 1):
            print(f"[{i}/{len(questions)}] {question}", flush=True)
            records.append(probe_question(store, question, args.base_url,
                                          key, models))
    finally:
        store.close()
    report = render_report(records, models)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(report, encoding="utf-8")
    print(f"отчёт: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
