"""Console interface for the PDF knowledge graph: ``python -m pdfgraph``.

Subcommands
-----------
``build <prepared_dir> <store_path> --type <ВС> [--registry <path>]``
    Reads every ``*.json`` under ``prepared_dir`` (recursively) with
    :func:`pdfprepare.output.read_result`, assembles the graph with
    :func:`pdfgraph.build.build` and prints :meth:`pdfgraph.store.Store.stats`.
    Then it parses the ``<stem>.report.txt`` re-scan report lying next to
    every JSON and marks those sheets with :meth:`Store.mark_defect`
    (idempotent; blank divider sheets are never in the report, hence never
    marked). Without ``--registry`` no registry is read at all
    (``registry = {}``); with ``--registry`` but a missing file, a warning
    goes to stderr and the registry stays empty.

``ask "<вопрос>" --store <path> [--type <ВС>] [--json] [--search-mode <режим>] [--context <id>]
    Answers through :func:`pdfgraph.answer.build_answer` and **always** reports
    the :func:`pdfgraph.verify.verify_citations` result: one line per citation
    (document, sheet or sheet range, system code) plus a verdict — how many
    citations were confirmed, or the refusal reason. A cited table
    continuation whose previous sheet is also cited prints as «листы 7–8».
    ``--search-mode`` переопределяет режим гибридного поиска
    (``lexical | hybrid_gated | hybrid_full``); по умолчанию берётся
    ``PDFGRAPH_SEARCH_MODE``, иначе ``hybrid_gated``.
    Ф1.4: размытый вопрос с непроверенной конкретикой даёт уточняющий
    вопрос вместо отказа (текст: «Требуется уточнение» и нумерованные
    варианты; ``--json``: поле ``clarify``) — код 3. ``--context <id>``
    включает память диалога (:mod:`pdfgraph.session`): реплика сливается
    с темой последнего уточнения, диалог хранится в ``dialog-<id>.json``
    рядом с графом (максимум три последние реплики); третье уточнение
    подряд превращается в детерминированный отказ о «лимите уточнений»
    (код 1). Без ``--context`` поведение прежнее одиночное.
    К73: модель в консоли включается только явными флагами — ``--synthesis``
    (пересказ найденных листов, как галочка синтеза в GUI) и ``--rag-fusion``
    (расширение запроса моделью для поиска); ``--no-llm`` гасит оба даже при
    заданном ключе. Без флагов ``ask`` работает как раньше, ключ не читается.
    Ключ и адрес берутся из ``PDFGRAPH_WEB_MODEL_*`` через
    :func:`pdfgraph.rag_fusion.web_model_settings`. Вывод модели печатается
    отдельным блоком «Сформулировано моделью» перед цитатами (в ``--json`` —
    поля ``formulation``/``model_notice``); цитаты остаются дословными и
    проверяются :func:`pdfgraph.verify.verify_citations`. Нет ключа, сбой
    вызова или неподтвердившийся вывод — обычный ответ по правилам плюс
    уведомление; коды выхода от модели не зависят (судья — правила).

``emb-index <store_path> [--chunk-size N] [--rebuild]``
    Ф1.0: пересчитывает флаги «продолжение таблицы» и строит постраничный
    чанк-векторный индекс (e5-small ONNX int8, офлайн; модель ставит
    ``scripts/fetch_models.ps1``, каталог — ``PDFGRAPH_MODELS_DIR``).
    Модель не найдена → печать ошибки и код 2. Идемпотентно: без
    ``--rebuild`` уже закодированные листы не пересчитываются.

Exit codes (project contract: an answer is only trustworthy with verified
citations):
    0 — answered and every citation verified;
    1 — refusal, or at least one citation failed verification
        (in ``--json`` mode the same fact is the ``verified`` field);
    2 — usage/environment error (no JSON to build from, unreadable JSON,
        store file missing or not a database, invalid ``--context`` id;
        a missing registry file is only a warning);
    3 — a clarifying question is issued instead of the answer (Ф1.4); in
        ``--json`` the same fact is the ``clarify`` field.
"""

import argparse
import dataclasses
import glob
import json
import logging
import os
import pathlib
import sqlite3
import sys
from datetime import datetime

from pdfgraph.answer import Answer, build_answer
from pdfgraph.corrections import apply_memory
from pdfgraph.query import ROLE_LABELS
from pdfgraph.build import (
    auto_embeddings,
    build,
    mark_defects,
    mark_flags_auto,
)
from pdfgraph.paths import resolve_store_path
from pdfgraph.session import Session, load_context, save_context
from pdfgraph.store import Store
from pdfgraph.verify import CitationCheck, all_verified, verify_citations
from pdfprepare.output import read_result
from pdfprepare.registry import parse_registry


def _open_store(path: str) -> Store | None:
    """Open the SQLite store, reporting failures instead of crashing."""
    try:
        return Store(path)
    except sqlite3.Error as exc:
        print(f"error: cannot open store {path!r}: {exc}", file=sys.stderr)
        return None


def _load_registry(path: str | None) -> dict[str, str]:
    """Registry for ``build``: ``--registry`` absent or unreadable -> ``{}``.

    Without the flag no file is consulted at all (contract of task 2.6,
    review round 1). With the flag but a missing file: a warning on stderr
    and an empty registry, mirroring the warning style of
    :func:`pdfprepare.cli.main`.
    """
    if path is None:
        return {}
    if os.path.isfile(path):
        return parse_registry(path)
    print(
        f"warning: registry file not found: {path!r}; "
        "system labels come from page text only",
        file=sys.stderr,
    )
    return {}


def _cmd_build(args: argparse.Namespace) -> int:
    """Fill the store from prepared-document JSON; report stats."""
    paths = sorted(glob.glob(os.path.join(args.prepared_dir, "**", "*.json"),
                              recursive=True))
    if not paths:
        print(f"error: no *.json under {args.prepared_dir!r}", file=sys.stderr)
        return 2

    registry = _load_registry(args.registry)

    results = []
    for path in paths:
        try:
            result = read_result(path)
            # The JSON's position in the recursively searched prepared tree is
            # the stable identity; the source PDF may live elsewhere or share
            # its basename with another input. Its matching prepared PDF has
            # the same relative path with a .pdf suffix.
            relative_pdf = os.path.splitext(os.path.relpath(
                path, args.prepared_dir
            ))[0]
            if not relative_pdf.lower().endswith(".pdf"):
                relative_pdf += ".pdf"
            result = dataclasses.replace(
                result,
                source_path=os.path.join(args.prepared_dir, relative_pdf),
            )
            results.append(result)
        except (OSError, ValueError) as exc:  # JSONDecodeError ⊂ ValueError
            print(f"error: cannot read {path!r}: {exc}", file=sys.stderr)
            return 2

    store = _open_store(args.store_path)
    if store is None:
        return 2
    try:
        stats = build(results, args.aircraft_type, registry, store,
                      root=args.prepared_dir)
        defects = mark_defects(store, list(zip(paths, results)),
                               root=args.prepared_dir)
        flags = store.garbage_stats()
        # Ф1.0: векторный индекс строится сразу после сборки, если модель
        # уже скачана; без модели поведение build прежнее (тихий пропуск).
        try:
            emb_report = auto_embeddings(store)
        except Exception as exc:  # noqa: BLE001 — сборка графа важнее векторов
            print(f"warning: auto-embeddings skipped: {exc}", file=sys.stderr)
            emb_report = None
    finally:
        store.close()

    print(
        f"nodes={stats['nodes']} edges={stats['edges']} "
        f"sheets={stats['sheets']} pending={stats['pending']} "
        f"defects={defects} "
        f"rescan={flags['rescan']} service={flags['service']} "
        f"(документов: {len(results)})"
    )
    if emb_report:
        _safe_print(
            f"emb: chunks={emb_report['chunks']} "
            f"embedded={emb_report['embedded']} "
            f"version={emb_report['version']} "
            f"continuation={emb_report['continuation']}")
    return 0


def _base_aircraft_type(store: Store) -> str | None:
    """Единственный непустой тип листов базы (Ф0.3в, дефолт --type);
    типов нет или несколько — None (фильтр не ставится)."""
    rows = store._connection.execute(
        "SELECT DISTINCT aircraft_type FROM pages "
        "WHERE TRIM(COALESCE(aircraft_type, '')) <> ''").fetchall()
    return rows[0][0] if len(rows) == 1 else None


def _documents_meta(store: Store) -> dict[str, tuple[str, str, str]]:
    """{документ: (слой, применимость, ревизия)} для пометок цитат (Ф0.3в).

    Таблицы нет (старая база) — пустой словарь, отсутствие не глушится
    молча: пишется в лог.
    """
    try:
        rows = store._connection.execute(
            "SELECT document, layer, applicability_scope, "
            "applicability_serials, revision_no, revision_date "
            "FROM documents").fetchall()
    except (sqlite3.OperationalError, TypeError, AttributeError) as error:
        # Подделки store в тестах (Mock-connection) тоже означают «нет
        # данных»: пометки не добавляются, отсутствие не глушится молча.
        logging.warning("documents table unavailable: %s", error)
        return {}
    meta: dict[str, tuple[str, str, str]] = {}
    for document, layer, scope, serials, revision_no, revision_date in rows:
        if scope == "serials" and serials:
            applicability = f"serials: {serials}"
        else:
            applicability = scope
        if revision_no is not None and revision_date:
            revision = f"изм. {revision_no} от {revision_date}"
        else:
            revision = revision_date or ""
        meta[document] = (layer or "", applicability, revision)
    return meta


def _evidence_rows(answer: Answer, checks: list[CitationCheck],
                   store: Store | None = None) -> list[dict]:
    """One row per citation: where it points, the sheet's code and the verdict.

    Ф0.3в: каждая строка дополняется полями документа из таблицы
    documents — ``doc_layer``, ``doc_applicability``, ``doc_revision``
    (пусто, если строки нет или таблица недоступна); текстовый рендер
    печатает их строкой, json-контракт расширяется аддитивно.
    Текстовый рендер принимает store отдельно, чтобы лист-продолжение
    печатался диапазоном «листы 7–8» (:func:`_print_text`).
    """
    by_sheet = {(fragment.document, fragment.page): fragment
                for fragment in answer.fragments}
    meta = _documents_meta(store) if store is not None else {}
    rows = []
    for check in checks:
        fragment = by_sheet.get((check.document, check.page))
        doc_layer, doc_applicability, doc_revision = meta.get(
            check.document, ("", "", ""))
        rows.append({
            "claim_index": check.claim_index,
            "document": check.document,
            "page": check.page,
            "system_code": fragment.system_code if fragment else "",
            "subsystem_code": fragment.subsystem_code if fragment else "",
            "ok": check.ok,
            "reason": check.reason,
            "doc_layer": doc_layer,
            "doc_applicability": doc_applicability,
            "doc_revision": doc_revision,
        })
    return rows


def _print_json(answer: Answer, rows: list[dict], verified: bool,
                formulation: str = "", formulation_model: str = "",
                model_notice: str = "") -> None:
    """Machine-readable answer: claims with citations, fragments, verdict.

    К73: ``formulation`` — пересказ листов моделью (аддитивное поле),
    ``model_notice`` — почему вывода модели нет. Без флагов CLI оба пусты
    и JSON прежний.
    """
    claims = [
        {
            "text": claim.text,
            # Ф2.3: человеческий абзац аддитивно; text остаётся дословным.
            "answer_text": claim.answer_text,
            "evidence": list(claim.evidence),
            "citations": [row for row in rows if row["claim_index"] == index],
        }
        for index, claim in enumerate(answer.claims)
    ]
    payload = {
        "question": answer.question,
        "refusal": answer.refusal,
        "reason": answer.reason,
        "verified": verified,
        "claims": claims,
        "fragments": [dataclasses.asdict(fragment)
                      for fragment in answer.fragments],
    }
    # Ф1.4: уточняющий вопрос вместо отказа — поле clarify; при отказе
    # и при обычном ответе ключ не появляется.
    if answer.clarification and not answer.refusal:
        payload["clarify"] = {
            "question": str(answer.clarification.get("question", "")),
            "options": [dict(option) for option
                        in answer.clarification.get("options", [])],
        }
    # К-21: выбор книги двигателя — отдельный исход, не ``clarify``; цитат
    # на этом шаге нет, в JSON уходит вопрос и нумерованные варианты.
    if getattr(answer, "engine_choice", None) and not answer.refusal:
        payload["engine_choice"] = {
            "question": str(answer.engine_choice.get("question", "")),
            "options": [dict(option) for option
                        in answer.engine_choice.get("options", [])],
        }
    # Ф1.7: окно соседних листов — отдельный список ссылок с подписью;
    # цитатами они не являются, в claims/citations не попадают.
    if getattr(answer, "neighbors", None) and not answer.refusal:
        payload["neighbors"] = [
            {"document": item["document"], "page": item["page"],
             "label": item["label"]}
            for item in answer.neighbors]
    # Ф0.3в: предупреждение о применимости документа-лидера к борту из
    # вопроса (ответ при этом выдаётся как раньше).
    if getattr(answer, "applicability_warning", ""):
        payload["applicability_warning"] = answer.applicability_warning
    # Ф2.10: статус «нормы не нашёл» для вопроса о параметре — строкой,
    # не цитатой; в claims/citations не попадает (отказ-конверсия несёт
    # его же в reason).
    if getattr(answer, "param_norm_missing", ""):
        payload["param_norm_missing"] = answer.param_norm_missing
    # Д1б: пометка «Описания назначения не нашёл…» — строкой, не цитатой.
    if getattr(answer, "page_kind_missing", ""):
        payload["page_kind_missing"] = answer.page_kind_missing
    # Ф1.9: запрошенные карты, которых нет в базе; строкой, не цитатой —
    # в claims/citations не попадает (печатается и при отказе).
    if getattr(answer, "techcard_missing", None):
        payload["techcard_missing"] = list(answer.techcard_missing)
    # Ф1.9б: карты раздела сверх лимита десяти.
    if getattr(answer, "techcard_more", 0):
        payload["techcard_more"] = answer.techcard_more
    # Ф2.5: карточки карт для отображения (аддитивно; не цитаты).
    if getattr(answer, "techcard", None):
        payload["techcard"] = [dataclasses.asdict(card)
                               for card in answer.techcard]
    # Д1б: в вариантах уточнения есть «▸» — консоль cp1251 её не кодирует;
    # _safe_print меняет только вывод консоли, JSON-данные не трогаются.
    # К-68: та же оговорка для длинного тире в строке вариантов карты.
    if getattr(answer, "techcard_variants", None):
        payload["techcard_variants"] = list(answer.techcard_variants)
    if getattr(answer, "techcard_similar", None):
        payload["techcard_similar"] = list(answer.techcard_similar)
    # К73: формулировка модели — аддитивное поле, как в вебе; claims и
    # citations остаются дословными и проверяются verify как прежде.
    if formulation:
        payload["formulation"] = {"text": formulation,
                                  "model": formulation_model}
    if model_notice:
        payload["model_notice"] = model_notice
    _safe_print(json.dumps(payload, ensure_ascii=False, indent=2))


def _continuation_sheet_label(store: Store, fragment, cited: set) -> str:
    """Метка листа цитаты; лист-продолжение таблицы → «листы 7–8».

    Диапазон показывается, только когда предыдущий лист тоже процитирован:
    иначе проверенный текст принадлежит одному листу, и указание чужого
    диапазона нарушило бы честность доказательства (Ф1.0).
    """
    document, page = fragment.document, fragment.page
    shown = document or "?"
    if (page > 1 and (document, page - 1) in cited
            and store.is_continuation(document, page)):
        return f"{shown} листы {page - 1}–{page}"
    return f"{shown} лист {page}"


def _print_text(answer: Answer, rows: list[dict], verified: bool,
                store: Store | None = None, formulation: str = "",
                model_notice: str = "") -> None:
    """Human-readable answer: claims, «Доказательства» block, verdict.

    С ``store`` лист-продолжение, чей предыдущий лист тоже процитирован,
    печатается диапазоном «листы 7–8»; без ``store`` вывод прежний.

    К73: ``formulation`` — пересказ листов моделью, отдельный блок перед
    «Доказательствами»; ``model_notice`` — честное уведомление, почему
    вывода модели нет. Без флагов CLI оба пусты и печать прежняя.
    """
    print(f"Вопрос: {answer.question}")
    if answer.clarification and not answer.refusal:
        # Ф1.4: уточняющий вопрос вместо отказа — нумерованные варианты.
        print("Требуется уточнение")
        for option in answer.clarification.get("options", []):
            print(f"  {option.get('id', '?')} — {option.get('label', '')}")
        return
    if getattr(answer, "engine_choice", None) and not answer.refusal:
        # К-21: вместо ответа — шаг выбора книги двигателя; цитат нет,
        # поэтому блоки доказательств и вердикт ниже не печатаются.
        print(str(answer.engine_choice.get("question", "")))
        for option in answer.engine_choice.get("options", []):
            print(f"  {option.get('id', '?')} — {option.get('label', '')}")
        return
    display = None
    if store is not None and not answer.refusal and not answer.techcard:
        from pdfgraph.humanize import (explain_display, is_explain_question,
                                       value_display)

        # Г2: ветку показа выбирают explain-маркеры вопроса. Стем «как»
        # в value-маркерах ловит и «как устроен», поэтому порядок
        # value→explain тут не годится: вопрос-значение («какое
        # давление») explain-маркеров не содержит.
        display = (explain_display(store, answer)
                   if is_explain_question(answer.question)
                   else value_display(store, answer))
    if getattr(answer, "techcard_variants", None):
        # К-68: карта есть в нескольких книгах — варианты строками, по
        # одной на книгу; выбор за инженером (уточнение, код 3).
        print(f"Карта {answer.techcard_variants[0]['number']} есть в "
              f"{len(answer.techcard_variants)} книгах — уточните, какая нужна:")
        for row in answer.techcard_variants:
            title = f" — {row['title']}" if row.get("title") else ""
            print(f"  - {row['document']} лист {row['page']}{title}")
    if getattr(answer, "techcard_similar", None):
        # К-68: близкий номер — другая карта; пометка, не ответ.
        print("  Похожий номер, не эта карта:")
        for row in answer.techcard_similar:
            title = f" — {row['title']}" if row.get("title") else ""
            print(f"  - {row['note']}: {row['document']} лист "
                  f"{row['page']}{title}")
    if answer.techcard and not getattr(answer, "techcard_variants", None):
        # Ф2.5: карточный ответ — блок карты без сырых сниппетов; цитаты
        # проверяются дальше (блок «Доказательства»). К-68: когда карт
        # несколько, выше уже напечатаны варианты по книгам — повторять
        # карточку первой книги значит показать её как единственную.
        for card in answer.techcard:
            print(f"Карта {card.number}")
            if card.title:
                print(f"  Наименование работы: {card.title}")
            if card.labor:
                print(f"  Трудоёмкость: {card.labor}")
            # Ф2.8: карта найдена только в дополнении — пометка применимости.
            if getattr(card, "applicability", ""):
                print(f"  {card.applicability}")
            for sheet in card.sheets:
                line = f"  - {sheet.document} лист {sheet.page} — {sheet.role}"
                # Ф2.9: метка многолистовой карты («начало карты»/
                # «продолжение»), если есть.
                if getattr(sheet, "part", ""):
                    line += f" ({sheet.part})"
                print(line)
    elif display is not None:
        # Г1: вопрос-значение — короткий показ: пункты норм → источник
        # (обе нумерации) → свёрнутая цитата. Г2: объяснительный вопрос —
        # та же структура; note — пометка fallback или честная фраза.
        # Claim.text дословный и проверяется ниже в «Доказательствах»,
        # показ его не меняет.
        print("Ответ:")
        if display.get("note"):
            _safe_print(f"  {display['note']}")
        if display["items"]:
            for item in display["items"]:
                _safe_print(f"  - {item}")
        elif not display.get("note"):
            from pdfgraph.humanize import no_norm_message

            _safe_print("  " + no_norm_message(
                getattr(answer, "neighbors", None)))
        _safe_print(f"  {display['source']}")
        _safe_print(f"  → открыть лист: {display['source_url']}")
        _safe_print("  ▸ Показать цитату с листа")
        _safe_print(f"    {display['quote']}")
    elif answer.claims:
        print("Ответ:")
        # Ф2.3: человеческий абзац (answer_text) — над цитатой; сам
        # claim.text остаётся дословным сниппетом и проверяется verify.
        printed_paragraph = False
        for claim in answer.claims:
            if claim.answer_text and not printed_paragraph:
                _safe_print(f"  {claim.answer_text}")
                printed_paragraph = True
            else:
                print(f"  - {claim.text}")
    # К73: отдельный блок формулировки модели перед цитатами. Подпись
    # обязательна: это текст модели, а не дословная цитата листа (§1 п.8).
    if formulation:
        print("Сформулировано моделью:")
        _safe_print(f"  {formulation}")
        print("  ─── далее дословные цитаты листов ───")
    if model_notice:
        print(model_notice)
    if rows:
        by_sheet = {(fragment.document, fragment.page): fragment
                    for fragment in answer.fragments}
        print("Доказательства:")
        for row in rows:
            fragment = by_sheet.get((row["document"], row["page"]))
            if store is not None and fragment is not None:
                sheet = _continuation_sheet_label(store, fragment, by_sheet)
            else:
                sheet = f"{row['document'] or '?'} лист {row['page']}"
            code = row["system_code"] or row["subsystem_code"] or "без кода"
            mark = "ok" if row["ok"] else "НЕ ПОДТВЕРЖДЕНА"
            line = f"  [{mark}] {sheet} код {code}"
            # Ф1.9б: роль документа результата карты — «как/когда выполняется».
            role = ROLE_LABELS.get(getattr(fragment, "role", ""), "") \
                if fragment is not None else ""
            if role:
                line += f" — {role}"
            # Ф0.3в: слой и применимость документа цитаты.
            if row.get("doc_layer"):
                line += (f" — слой {row['doc_layer']}, применимость "
                         f"{row['doc_applicability']}")
                if row.get("doc_revision"):
                    line += f", ревизия {row['doc_revision']}"
            if not row["ok"] and row["reason"]:
                line += f" — {row['reason']}"
            print(line)
    # Ф1.7: окно соседних листов — ссылка и подпись, не цитаты; при отказе
    # ответа нет, блок не печатается.
    if getattr(answer, "neighbors", None) and not answer.refusal:
        print("Соседние листы (может быть продолжение):")
        for item in answer.neighbors:
            print(f"  {item['document'] or '?'} лист {item['page']}"
                  f" — {item['label']}")
    # Ф1.9: запрошенные карты, которых нет в базе; печатается и при отказе —
    # инженер, запросивший три карты и получивший две без пояснения, решит,
    # что комплект полный.
    for key in getattr(answer, "techcard_missing", None) or []:
        print(f"Карта {key} в базе не найдена")
    # Ф2.10: статус «нормы не нашёл» для вопроса о параметре. При
    # отказе-конверсии он же напечатан в reason ниже — не дублируется.
    if getattr(answer, "param_norm_missing", "") and not answer.refusal:
        print(answer.param_norm_missing)
    # Д1б: честная пометка о ненайденном описании назначения; ответ выдан.
    if getattr(answer, "page_kind_missing", "") and not answer.refusal:
        _safe_print(answer.page_kind_missing)
    # Ф1.9б: карты раздела, не попавшие в выдачу после лимита десяти.
    more = getattr(answer, "techcard_more", 0)
    if more:
        print(f"Ещё {more} карт раздела")
    # Результат verify_citations печатается всегда: количество цитат и вердикт.
    ok = sum(1 for row in rows if row["ok"])
    print(f"Подтверждено {ok} из {len(rows)}")
    if answer.refusal:
        # Причина отказа печатается на stdout: она и есть ответ инструмента.
        print(f"Отказ: {answer.reason}")
    elif not verified:
        print("Вердикт: ответ неполный — есть неподтверждённые цитаты")
    else:
        print("Вердикт: все цитаты подтверждены")


def _record_session(session: Session, answer: Answer) -> None:
    """Дописать реплику диалога в сессию и сохранить файл (Ф1.4)."""
    if answer.refusal:
        session.record(answer.question, "refuse", reason=answer.reason)
    elif answer.clarification:
        session.record(
            answer.question, "clarify",
            reason=str(answer.clarification.get("reason", "")),
            options=list(answer.clarification.get("options", [])))
    elif getattr(answer, "engine_choice", None):
        # К-21: исход «выбор книги» — свой ярлык в сессии, чтобы
        # :meth:`Session.pending_engine` нашёл вариант на следующей реплике
        # и не считался лимитом уточнений.
        session.record(
            answer.question, "ask_engine",
            reason=str(answer.engine_choice.get("reason", "")),
            options=list(answer.engine_choice.get("options", [])))
    else:
        session.record(answer.question, "answer")
    save_context(session)


def _llm_plan(args: argparse.Namespace):
    """К73: что включает модель для этого запуска ``ask``.

    Возвращает четвёрку ``(use_synthesis, use_rag_fusion, settings, notice)``:

    * без флагов оба флага ``False``, ``settings`` не читается вовсе —
      поведение ``ask`` прежнее (карточка К73, пункт 1);
    * ``--synthesis``/``--rag-fusion`` требуют ключа: он читается через
      :func:`pdfgraph.rag_fusion.web_model_settings`, второй раз ключ не
      разбирается;
    * ``--no-llm`` сильнее обоих флагов — модель выключена даже при ключе.

    Четвёртый элемент — уведомление для человека: флаг просили, а ключа нет.
    """
    if getattr(args, "no_llm", False):
        return False, False, None, ""
    want_synthesis = bool(getattr(args, "synthesis", False))
    want_rag = bool(getattr(args, "rag_fusion", False))
    if not (want_synthesis or want_rag):
        return False, False, None, ""
    from pdfgraph.rag_fusion import web_model_settings

    settings = web_model_settings()
    if settings is None:
        # К-63: ключ не задан — обычный ответ по правилам, но об этом
        # говорим явно: иначе запрошенная модель неотличима от её отсутствия.
        return (False, False, None,
                "Модель не задана (нет ключа PDFGRAPH_WEB_MODEL_KEY) — "
                "показан обычный ответ по правилам.")
    return want_synthesis, want_rag, settings, ""


def _formulate_block(answer: Answer, settings, question: str,
                     store: Store) -> tuple[str, str]:
    """К73: формулировка модели и уведомление — как в вебе (К61/К63/К69).

    Модель не ищет и не судит: она только пересказывает найденные листы.
    Пустой текст означает «вывода нет»; причина — в уведомлении.
    """
    from pdfgraph.rag_fusion import (WEB_MODEL_UNVERIFIED_VALUES,
                                     formulate_answer, last_rejection)

    # К73: формулировка — вспомогательный слой. Сеть вызывается один раз;
    # её сбой уже поглощён внутри formulate_answer (RuntimeError → None),
    # поэтому здесь достаточно защиты от прочих неожиданных ошибок.
    try:
        text = formulate_answer(store, question, answer.fragments,
                                settings=settings) or ""
    except Exception as exc:  # noqa: BLE001 — ЛЮБОЙ сбой модели не отменяет ответ
        # Правила уже решили «ответ», вызов модели не превращает его в
        # ошибку (карточка К73: коды 0/1/2/3 от модели не зависят).
        # Ошибка не глотается: причина уходит в лог на stderr.
        logging.getLogger(__name__).warning(
            "формулировка модели не удалась: %s: %s",
            type(exc).__name__, exc)
        return "", (f"Модель ({settings.model}) не ответила (сбой вызова: "
                    f"{type(exc).__name__}) — показан обычный ответ "
                    "по правилам.")
    if text:
        return text, ""
    if last_rejection() == WEB_MODEL_UNVERIFIED_VALUES:
        return "", (f"Вывод модели ({settings.model}) не прошёл проверку "
                    "по тексту листов — показан обычный ответ по правилам.")
    return "", (f"Модель ({settings.model}) не ответила (сбой вызова или "
                "таймаут) — показан обычный ответ по правилам.")


def _cmd_ask(args: argparse.Namespace) -> int:
    """Ответить на вопрос и напечатать вердикт проверки цитат.

    Ф1.4: с ``--context`` работает память диалога — реплики ведутся в
    файле сессии рядом с графом; уточняющий вопрос (поле
    ``clarification`` ответа) завершает команду кодом 3, а третье
    уточнение подряд — детерминированный отказ без обращения к поиску.
    К-21: шаг «выбор книги двигателя» (поле ``engine_choice``) — отдельный
    исход, тоже код 3; книга из ответа-кода уходит в поиск фильтром.
    """
    if args.debug:
        logging.basicConfig(
            level=logging.DEBUG, stream=sys.stderr,
            format="%(levelname)s %(name)s: %(message)s")
    try:
        store_path = resolve_store_path(args.store_path)
    except FileNotFoundError as exc:
        # Same contract as before (exit 2, «run 'pdfgraph build' first»);
        # Stage 2 adds the exact list of paths the resolver checked.
        print(f"error: store not found: {args.store_path!r} "
              "(run 'pdfgraph build' first)", file=sys.stderr)
        print(str(exc), file=sys.stderr)
        return 2

    store = _open_store(store_path)
    if store is None:
        return 2

    # Ф0.3в: --type/--aircraft-type без значения — текущий тип базы
    # (единственный непустой тип листов); определить не удалось —
    # фильтр не ставится. Решение печатается только в текстовом режиме:
    # stdout в --json остаётся чистым JSON.
    if not getattr(args, "aircraft_type", None):
        args.aircraft_type = _base_aircraft_type(store)
        if args.aircraft_type and not args.as_json:
            print(f"Фильтр по типу ВС: {args.aircraft_type} "
                  f"(тип базы по умолчанию)")

    session = None
    answer: Answer | None = None
    verified = False
    # К73: флаги модели разбираются один раз до поиска; без флагов
    # настройки не читаются вовсе — поведение прежнее.
    (use_synthesis, use_rag_fusion,
     llm_settings, llm_notice) = _llm_plan(args)
    try:
        if getattr(args, "context", None):
            try:
                session = load_context(str(store_path), args.context)
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            # Ф1.4: третье уточнение подряд — отказ без поиска; реплика
            # отказa дописывается в сессию здесь, общий блок ниже её
            # не дублирует.
            if session.clarify_limit_reached():
                merged = session.refine(args.question)
                answer = Answer(
                    question=merged,
                    claims=[],
                    fragments=[],
                    refusal=True,
                    reason="лимит уточнений: исчерпаны два уточнения "
                           "подряд — задайте вопрос целиком, ответ по "
                           "номеру варианта невозможен",
                )
                session.record(merged, "refuse", reason=answer.reason)
                save_context(session)
                verified = False
                if args.as_json:
                    _print_json(answer, [], False)
                else:
                    _print_text(answer, [], False)
                return 1  # finally закроет store
            # К-21: ответ-код на шаге выбора книги — двигатель берётся из
            # варианта прошлой реплики; тема вопроса при этом не меняется.
            # Пустая строка значит «шага не было»: в build_answer уходит
            # None, иначе фильтр «книга не задана» не отличить от пустой.
            engine = session.pending_engine(args.question) or None
            question = session.refine(args.question)
        else:
            question = args.question
            engine = None
        answer = build_answer(store, question, args.aircraft_type,
                              use_rag_fusion=use_rag_fusion,
                              use_synthesis=use_synthesis,
                              llm_settings=llm_settings,
                              search_mode=args.search_mode, engine=engine)
        # К73: синтез claims — вспомогательный слой. Если модель упала
        # («LLM недоступен: …»), поиск не повторяется: второй вызов идёт
        # БЕЗ модели и приносит листы, которые уже были найдены. Отказ
        # правил (не связанный с моделью) остаётся отказом как есть.
        if (use_synthesis and answer.refusal
                and str(answer.reason).startswith("LLM недоступен")):
            logging.getLogger(__name__).warning(
                "синтез claims не удался (%s) — ответ строится по правилам",
                answer.reason)
            answer = build_answer(store, question, args.aircraft_type,
                                  use_rag_fusion=use_rag_fusion,
                                  llm_settings=llm_settings,
                                  search_mode=args.search_mode, engine=engine)
        # К-59: память исправлений — отзыв инженера (feedback.jsonl)
        # поднимает запомненный лист; журнала нет — ответ не меняется.
        answer = apply_memory(store, str(store_path), question, answer)
        # К73: формулировка модели — только для исхода «ответ», отдельным
        # блоком перед цитатами (как в вебе после К71). Сбой вызова и
        # неподтвердившийся вывод дают уведомление, а не ошибку: судьёй
        # остаются правила, код выхода от модели не зависит.
        formulation = ""
        model_notice = llm_notice
        if (llm_settings is not None and not answer.refusal
                and not answer.clarification
                and not getattr(answer, "engine_choice", None)
                and answer.fragments):
            formulation, model_notice = _formulate_block(
                answer, llm_settings, question, store)

        checks = verify_citations(answer, store)
        # Печать идёт до закрытия store: текстовый рендер проверяет
        # store.is_continuation у листов-продолжений, процитированных
        # парой «листы 7–8» (Ф1.3б.1; печать после close падала с
        # sqlite3.ProgrammingError на закрытой БД).
        verified = all_verified(checks) and not answer.refusal
        rows = _evidence_rows(answer, checks, store)
        if args.as_json:
            _print_json(answer, rows, verified, formulation,
                        llm_settings.model if llm_settings else "",
                        model_notice)
        else:
            _print_text(answer, rows, verified, store,
                        formulation=formulation, model_notice=model_notice)
        if session is not None:
            _record_session(session, answer)
    finally:
        store.close()
    if (answer is not None and not answer.refusal
            and (answer.clarification
                 or getattr(answer, "engine_choice", None)
                 # К-68: карта есть в нескольких книгах — это уточнение
                 # «какая книга нужна», цитат нет (инвариант §1.4).
                 or getattr(answer, "techcard_variants", None))):
        return 3
    return 0 if verified else 1


def _log_duplicate(
    store_path: str, action: str, name: str,
    canonical: str, reason: str, sheets: int,
) -> None:
    """Append one audit line to duplicates.log next to the graph file."""
    log_path = pathlib.Path(store_path).with_name("duplicates.log")
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = (
        f"{stamp} {action} name={name} canonical={canonical} "
        f"reason={reason} sheets={sheets}\n"
    )
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(line)


def _log_documents(store_path: str, action: str, document: str,
                   detail: str) -> None:
    """Append one audit line to documents.log next to the graph (Ф0.3б)."""
    log_path = pathlib.Path(store_path).with_name("documents.log")
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(f"{stamp} {action} document={document} {detail}\n")


def _log_garbage(store_path: str, action: str, document: str,
                 page: int, reason: str, changed: bool) -> None:
    """Append one audit line to garbage.log next to the graph file (0.2)."""
    log_path = pathlib.Path(store_path).with_name("garbage.log")
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = (
        f"{stamp} {action} document={document} page={page} "
        f"reason={reason} changed={int(changed)}\n"
    )
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(line)


def _safe_print(text: str, stream=None) -> None:
    """Print text, surviving console encodings lacking some characters.

    Реальная Windows-консоль (cp1251/cp866) не содержит «→» и «…»:
    TextIOWrapper бросает UnicodeEncodeError при печати. Замена
    непредставимых знаков на «?» затрагивает только вывод консоли;
    данные базы и duplicates.log остаются нетронутыми.
    """
    stream = stream if stream is not None else sys.stdout
    try:
        stream.write(text + "\n")
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "ascii"
        stream.write((text + "\n").encode(encoding, "replace")
                     .decode(encoding, "replace"))


def _cmd_mark_duplicate(args: argparse.Namespace) -> int:
    """Mark a document duplicate; its sheets leave every search branch."""
    store_path = pathlib.Path(resolve_store_path(args.store_path))
    if not store_path.exists():
        print(f"error: store not found: {args.store_path!r} "
              "(run 'pdfgraph build' first)", file=sys.stderr)
        return 2
    if args.name == args.canonical:
        print("error: --name must differ from --canonical", file=sys.stderr)
        return 2
    store = Store(str(store_path))
    try:
        try:
            touched = store.mark_duplicate(
                args.name, args.canonical, reason=args.reason)
        except (LookupError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        _log_duplicate(str(store_path), "mark-duplicate", args.name,
                       args.canonical, args.reason, len(touched))
        if touched:
            listed = ", ".join(str(page) for _doc, page in touched)
            _safe_print(f"mark-duplicate: «{args.name}» → канон "
                        f"«{args.canonical}»; листов скрыто: {len(touched)} "
                        f"({listed})")
            for document, page in touched:
                text = store.page_text(document, page)
                quote = (text[:70] + "…") if len(text) > 70 else text
                _safe_print(f"  лист {page}: {quote}")
        else:
            _safe_print(f"mark-duplicate: «{args.name}» → канон "
                        f"«{args.canonical}»; повторная пометка, список "
                        "листов не изменился")
        _safe_print("Пометка записана в document_aliases (дубль исключён "
                    "из всех веток поиска; листы и текст не удалялись)")
    finally:
        store.close()
    return 0


def _cmd_unmark_duplicate(args: argparse.Namespace) -> int:
    """Remove the duplicate mark; sheets return to every search branch."""
    store_path = pathlib.Path(resolve_store_path(args.store_path))
    if not store_path.exists():
        print(f"error: store not found: {args.store_path!r} "
              "(run 'pdfgraph build' first)", file=sys.stderr)
        return 2
    store = Store(str(store_path))
    try:
        orphan_marked = store.unmark_duplicate(args.name)
        if orphan_marked:
            _safe_print(f"unmark-duplicate: «{args.name}» пометка снята; "
                        "строка канона удалена из document_aliases (на "
                        "неё не указывал ни один дубль)")
        else:
            _safe_print(f"unmark-duplicate: «{args.name}» пометка снята "
                        "(или отсутствовала); строка канона не удалялась")
        _log_duplicate(str(store_path), "unmark-duplicate", args.name,
                       "", "", 0)
    finally:
        store.close()
    return 0


def _cmd_mark_flag(args: argparse.Namespace, flag: str) -> int:
    """Ручная пометка листа (mark-rescan / mark-service); idempotent.

    Лист уходит из поисковых веток (см. Store._garbage_filter), текст и
    узлы сохраняются; повторная пометка — норма (код 0, changed=0).
    Ошибка листа — код 2.
    """
    store_path = pathlib.Path(resolve_store_path(args.store_path))
    if not store_path.exists():
        print(f"error: store not found: {args.store_path!r} "
              "(run 'pdfgraph build' first)", file=sys.stderr)
        return 2
    store = Store(str(store_path))
    try:
        try:
            changed = getattr(store, f"mark_{flag}")(
                args.document, args.page, args.reason)
        except LookupError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        _log_garbage(str(store_path), f"mark-{flag}", args.document,
                     args.page, args.reason, changed)
        text = store.page_text(args.document, args.page)
        quote = (text[:70] + "…") if len(text) > 70 else text
    finally:
        store.close()
    if changed:
        _safe_print(f"mark-{flag}: «{args.document}» лист {args.page} "
                    f"— {args.reason}")
        _safe_print(f"  лист {args.page}: {quote or '(без текста)'}")
        _safe_print(f"Пометка записана ({flag}); лист исключён из веток "
                    "поиска, цитаты остаются проверяемыми")
    else:
        _safe_print(f"mark-{flag}: «{args.document}» лист {args.page} "
                    "уже был помечен; причина сохранена прежней")
    return 0


def _cmd_unmark_flag(args: argparse.Namespace, flag: str) -> int:
    """Ручное снятие пометки листа (unmark-rescan / unmark-service)."""
    store_path = pathlib.Path(resolve_store_path(args.store_path))
    if not store_path.exists():
        print(f"error: store not found: {args.store_path!r} "
              "(run 'pdfgraph build' first)", file=sys.stderr)
        return 2
    store = Store(str(store_path))
    try:
        try:
            changed = getattr(store, f"unmark_{flag}")(
                args.document, args.page, args.reason)
        except LookupError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        _log_garbage(str(store_path), f"unmark-{flag}", args.document,
                     args.page, args.reason, changed)
    finally:
        store.close()
    if changed:
        _safe_print(f"unmark-{flag}: «{args.document}» лист {args.page} "
                    "пометка снята; лист возвращается в поисковые ветки, "
                    "авто-разметка его не перепометит (manual-защита)")
    else:
        _safe_print(f"unmark-{flag}: «{args.document}» лист {args.page} "
                    "не был помечен; причина «manual: снято» не записана")
    return 0


def _cmd_docs_list(args: argparse.Namespace) -> int:
    """CLI-handler: docs-list (Ф0.3б) — таблица документов с полями."""
    from pdfgraph.documents import get_row

    store = Store(args.store_path)
    try:
        rows = store._connection.execute(
            "SELECT document, family, aircraft_type, layer, target, "
            "applicability_serials, applicability_scope, "
            "applicability_source, revision_no, revision_date, "
            "supersedes, review_status, notes, aggregate FROM documents "
            "ORDER BY document").fetchall()
    finally:
        store.close()
    print(f"Документов: {len(rows)}")
    for row in rows:
        _safe_print(
            f"- {row[0]}\n"
            f"    family={row[1]} тип={row[2]} слой={row[3]} "
            f"цель={row[4] or '—'}\n"
            f"    применимость: scope={row[6]} борта=[{row[5] or '—'}] "
            f"источник={row[7]}\n"
            f"    ревизия: №{row[8] if row[8] is not None else '—'} "
            f"{row[9] or '—'}; supersedes={row[10] or '—'}\n"
            f"    агрегат={row[13] if row[13] is not None else 'не задан'}\n"
            f"    статус={row[11]} заметки={row[12] or '—'}")
    return 0


def _cmd_docs_fill(args: argparse.Namespace) -> int:
    """CLI-handler: docs-fill (Ф0.3б) — идемпотентное заполнение."""
    from pdfgraph.documents import fill_aggregates, fill_missing

    store = Store(args.store_path)
    try:
        stats = fill_missing(store)
        stats["aggregate"] = fill_aggregates(store)
    finally:
        store.close()
    _log_documents(args.store_path, "fill", "*",
                   " ".join(f"{key}={value}"
                            for key, value in stats.items()))
    print(" ".join(f"{key}={value}" for key, value in stats.items()))
    return 0


def _cmd_docs_set(args: argparse.Namespace) -> int:
    """CLI-handler: docs-set (Ф0.3б) — ручная правка, аудит в лог."""
    from pdfgraph.documents import set_fields

    store = Store(args.store_path)
    try:
        updated = set_fields(
            store, args.document, layer=args.layer, serials=args.serials,
            scope=args.scope, target=args.target, notes=args.notes)
    finally:
        store.close()
    detail = (f"layer={updated['layer']} serials="
              f"[{updated['applicability_serials']}] scope="
              f"{updated['applicability_scope']} source=manual")
    _log_documents(args.store_path, "set", args.document, detail)
    print(f"Обновлено: {args.document}; {detail}")
    return 0


def _cmd_docs_unset(args: argparse.Namespace) -> int:
    """CLI-handler: docs-unset (Ф0.3б) — откат к авто-значениям."""
    from pdfgraph.documents import unset_document

    store = Store(args.store_path)
    try:
        restored = unset_document(store, args.document)
    finally:
        store.close()
    _log_documents(args.store_path, "unset", args.document,
                   f"layer={restored['layer']} scope="
                   f"{restored['applicability_scope']} source="
                   f"{restored['applicability_source']}")
    print(f"Откат к авто-значениям: {args.document}")
    return 0


def _cmd_mark_rescan(args: argparse.Namespace) -> int:
    """CLI-handler: mark-rescan (needs_rescan)."""
    return _cmd_mark_flag(args, "rescan")


def _cmd_unmark_rescan(args: argparse.Namespace) -> int:
    """CLI-handler: unmark-rescan (needs_rescan)."""
    return _cmd_unmark_flag(args, "rescan")


def _cmd_mark_service(args: argparse.Namespace) -> int:
    """CLI-handler: mark-service (is_service)."""
    return _cmd_mark_flag(args, "service")


def _cmd_unmark_service(args: argparse.Namespace) -> int:
    """CLI-handler: unmark-service (is_service)."""
    return _cmd_unmark_flag(args, "service")


def _log_flags_run(store_path: str, rescan: int, service: int,
                   manual: int, changed: int) -> None:
    """Append one mark-flags-auto audit line to garbage.log (0.2а)."""
    log_path = pathlib.Path(store_path).with_name("garbage.log")
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = (f"{stamp} mark-flags-auto rescan={rescan} service={service} "
            f"manual={manual} changed={changed}\n")
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(line)


def _cmd_mark_flags_auto(args: argparse.Namespace) -> int:
    """Разовая авто-разметка готовой базы правилами 0.2 без пересборки.

    Те же правила, что при build (:func:`pdfgraph.build.mark_flags_auto`
    переиспользует ``_mark_page_flags``). Идемпотентно: авто-метки
    перезаписываются auto → auto, причины «manual: ...» не перезаписываются.
    Печатает счётчики (rescan/service — все авто и ручные вместе, manual —
    листы, помеченные вручную) и число изменённых листов; одна
    аудит-строка пишется в garbage.log рядом с базой.
    """
    store_path = pathlib.Path(resolve_store_path(args.store_path))
    if not store_path.exists():
        print(f"error: store not found: {args.store_path!r} "
              "(run 'pdfgraph build' first)", file=sys.stderr)
        return 2
    store = _open_store(str(store_path))
    if store is None:
        return 2
    try:
        changed = mark_flags_auto(store)
        flags = store.garbage_stats()
        manual = store._connection.execute(
            "SELECT COUNT(*) FROM pages WHERE "
            "(needs_rescan = 1 AND needs_rescan_reason LIKE 'manual:%') "
            "OR (is_service = 1 AND is_service_reason LIKE 'manual:%')"
        ).fetchone()[0]
    finally:
        store.close()
    _safe_print(
        f"mark-flags-auto: rescan={flags['rescan']} "
        f"service={flags['service']} manual={manual} changed={changed} "
        "(идемпотентно; причины «manual: …» не перезаписывались)")
    _log_flags_run(str(store_path), int(flags["rescan"]),
                   int(flags["service"]), int(manual), changed)
    return 0


def _cmd_emb_index(args: argparse.Namespace) -> int:
    """Ф1.0: пересчитать флаги продолжений и построить индекс.

    Модель не скачана (``FileNotFoundError``) или не установлен onnxruntime
    (``ImportError``) — печать ошибки и код 2. Идемпотентно: уже закодированные
    листы не пересчитываются без ``--rebuild``; флаги «продолжение таблицы»
    пересчитываются всегда. Печатает счётчики чанков,
    закодированных листов, версию индекса и число листов с продолжением.
    """
    from pdfgraph import embedding

    store_path = pathlib.Path(resolve_store_path(args.store_path))
    if not store_path.exists():
        print(f"error: store not found: {args.store_path!r} "
              "(run 'pdfgraph build' first)", file=sys.stderr)
        return 2
    try:
        embedding.model_file_paths(None)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    store = _open_store(str(store_path))
    if store is None:
        return 2
    try:
        if args.chunk_size is not None and args.chunk_size <= 0:
            print("error: --chunk-size must be a positive integer",
                  file=sys.stderr)
            return 2
        embedding.write_continuation_flags(store)
        kwargs = {}
        if args.chunk_size is not None:
            kwargs["chunk_size"] = args.chunk_size
        report = embedding.build_page_embeddings(
            store, rebuild=args.rebuild, **kwargs)
        continuations = sum(
            1 for document, page in store.searchable_pages()
            if store.is_continuation(document, page))
    except (FileNotFoundError, ImportError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        store.close()
    _safe_print(
        f"emb-index: chunks={report['chunks']} "
        f"embedded={report['embedded']} version={report['version']} "
        f"continuation={continuations}")
    return 0


def _cmd_reindex_text(args: argparse.Namespace) -> int:
    """Ф1.11: пересобрать поисковый индекс (pages_fts, pages_fts_trigram)
    из pages.text с правилами чистки textclean.

    pages.text не меняется (цитаты дословные), OCR не запускается,
    векторы не пересчитываются; идемпотентно.
    """
    from pdfgraph.textclean import digit_bases_from_connection, search_body

    store = Store(args.store_path)
    try:
        rows = store._connection.execute(
            "SELECT document, page, text FROM pages "
            "ORDER BY document, page").fetchall()
        # К-45: триггер «основа встречается в цифровом токене» требует
        # знания корпуса — основы собираются по текущему индексу до
        # перезаписи тела (переиндексация идемпотентна: тело всегда
        # строится от pages.text заново).
        digit_bases = digit_bases_from_connection(store._connection)
        for document, page, text in rows:
            # Ф1.11: чистка мусора. pages.text не меняется, OCR и
            # векторы не запускаются. К-45: в тело дописываются цифровые
            # варианты обозначений с OCR-«З».
            body = search_body(text, digit_bases)
            store.reindex_search_body(document, page, body)
    finally:
        store.close()
    print(f"Переиндексировано листов: {len(rows)}")
    return 0


def rebuild_chunk_index(store: Store) -> int:
    """Ф1.23а: пересобрать chunks_fts из pages.text (полный rebuild).

    Нарезка :func:`pdfgraph.embedding.chunk_page` (600/120) — та же, что
    у векторного канала; тело чанка чистится
    :func:`pdfgraph.textclean.clean_search_text` (Ф1.11). Идемпотентно:
    ``DELETE`` + вставка, повторный запуск не дублирует. Возвращает
    число записанных чанков.
    """
    from pdfgraph.embedding import chunk_page
    from pdfgraph.textclean import clean_search_text

    store._connection.execute("DELETE FROM chunks_fts")
    total = 0
    for document, page in store.searchable_pages():
        text = store.page_text(document, page)
        for chunk_ix, chunk in enumerate(chunk_page(text or "")):
            store._connection.execute(
                "INSERT INTO chunks_fts (chunk_ix, document, page, body) "
                "VALUES (?, ?, ?, ?)",
                (chunk_ix, document, page, clean_search_text(chunk)))
            total += 1
    store._connection.commit()
    return total


def _cmd_chunk_index(args: argparse.Namespace) -> int:
    """Ф1.23а: заполнить чанковый FTS-индекс (chunks_fts) для третьего
    канала поиска. pages.text, pages_fts и векторы не трогаются;
    идемпотентно; печатает счётчики и время."""
    import time

    from pdfgraph.embedding import CHUNK_SIZE, CHUNK_OVERLAP

    store = Store(args.store_path)
    try:
        pages_total = store._connection.execute(
            "SELECT COUNT(*) FROM pages").fetchone()[0]
        started = time.perf_counter()
        chunks_total = rebuild_chunk_index(store)
        elapsed = time.perf_counter() - started
    finally:
        store.close()
    print(f"Чанков проиндексировано: {chunks_total} "
          f"(листов {pages_total}; нарезка {CHUNK_SIZE}/{CHUNK_OVERLAP}); "
          f"время: {elapsed:.1f} c")
    return 0


def _feedback_summary(records: list[dict]) -> dict:
    """Сводка журнала промахов (Ф2.11): всего, по вопросам, с листом."""
    questions: dict[str, int] = {}
    with_correct = 0
    for record in records:
        question = str(record.get("question", ""))
        questions[question] = questions.get(question, 0) + 1
        if record.get("correct_sheet"):
            with_correct += 1
    return {
        "total": len(records),
        "with_correct_sheet": with_correct,
        "without_correct_sheet": len(records) - with_correct,
        "questions": questions,
    }


def _cmd_feedback_list(args: argparse.Namespace) -> int:
    """Ф2.11: сводка feedback.jsonl рядом с базой; --json — словарём.

    Журнал пишется веб-интерфейсом (кнопка «Это не то» / «Ответ в
    документах есть» / «Вопрос был понятен»); файла нет — нулевая сводка.
    """
    feedback_path = pathlib.Path(args.store_path).with_name("feedback.jsonl")
    records: list[dict] = []
    if feedback_path.is_file():
        with feedback_path.open("r", encoding="utf-8") as handle:
            for line_no, line in enumerate(handle, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as error:
                    # Битая строка не глушится молча: предупреждение в stderr.
                    print(f"warning: feedback.jsonl строка {line_no} "
                          f"пропущена ({error})", file=sys.stderr)
                    continue
                if isinstance(record, dict):
                    records.append(record)
    summary = _feedback_summary(records)
    if getattr(args, "as_json", False):
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    print(f"Записей: {summary['total']}")
    print(f"С указанным правильным листом: {summary['with_correct_sheet']}")
    print(f"Без правильного листа: {summary['without_correct_sheet']}")
    if summary["questions"]:
        print("По вопросам:")
        for question, count in summary["questions"].items():
            _safe_print(f"  {count} × {question}")
    return 0


def main(argv: list[str]) -> int:
    """Dispatch ``pdfgraph`` subcommands; return the process exit code."""
    parser = argparse.ArgumentParser(
        prog="pdfgraph",
        description="Knowledge graph over prepared PDF documents: build the "
                    "store and answer questions with machine-verified "
                    "citations.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    build_parser = commands.add_parser(
        "build", help="build the graph from prepared-document JSON.")
    build_parser.add_argument(
        "prepared_dir",
        help="Directory containing schema-v2 *.json results (searched "
             "recursively).")
    build_parser.add_argument(
        "store_path", help="SQLite graph file to create or update.")
    build_parser.add_argument(
        "--type", dest="aircraft_type", required=True, metavar="ВС",
        help="Aircraft type the documents belong to (e.g. Ми-8МТВ).")
    build_parser.add_argument(
        "--registry", default=None, metavar="PATH",
        help="ATA-100 code -> name registry file; without this flag no "
             "registry is read (labels come from the JSON system_names "
             "and page text).")
    build_parser.set_defaults(handler=_cmd_build)

    ask_parser = commands.add_parser(
        "ask", help="Answer a question; always print the citation verdict.")
    ask_parser.add_argument("question", help="Question in plain language.")
    ask_parser.add_argument(
        "--store", dest="store_path", required=True, metavar="PATH",
        help="SQLite graph file produced by 'build'.")
    ask_parser.add_argument(
        "--type", "--aircraft-type", dest="aircraft_type", default=None,
        metavar="ВС",
        help="Restrict answers to sheets of this aircraft type "
             "(Ф0.3в: default — the base's single aircraft type).")
    ask_parser.add_argument(
        "--json", dest="as_json", action="store_true",
        help="Print the answer as JSON (verified citations are the "
             "'verified' field).")
    ask_parser.add_argument(
        "--debug", action="store_true",
        help="Log the question→branch→SQL→count chain to stderr.")
    ask_parser.add_argument(
        "--search-mode", dest="search_mode", default=None,
        choices=("lexical", "hybrid_gated", "hybrid_full"),
        help="Override the hybrid search mode for this run "
             "(default: PDFGRAPH_SEARCH_MODE, else hybrid_gated).")
    ask_parser.add_argument(
        "--context", default=None, metavar="ID",
        help="Dialog id (1..64 chars [A-Za-z0-9_-], Ф1.4): the reply is "
             "merged with the topic of the last clarification and the "
             "dialogue is kept in dialog-ID.json next to the store; "
             "without the flag the run is single-shot.")
    ask_parser.add_argument(
        "--synthesis", action="store_true",
        help="К73: ask the configured LLM to summarise the found sheets "
             "(same as the GUI synthesis checkbox). Model settings come "
             "from PDFGRAPH_WEB_MODEL_*; without a key the usual "
             "extractive answer is printed with a notice.")
    ask_parser.add_argument(
        "--rag-fusion", dest="rag_fusion", action="store_true",
        help="К73: let the LLM expand the query for the search step "
             "(the same channel the web prototype uses).")
    ask_parser.add_argument(
        "--no-llm", dest="no_llm", action="store_true",
        help="К73: force the model off even when the key is configured; "
             "wins over --synthesis and --rag-fusion.")
    ask_parser.set_defaults(handler=_cmd_ask)

    mark_parser = commands.add_parser(
        "mark-duplicate",
        help="Mark a document duplicate (idempotent, audited).")
    mark_parser.add_argument("store_path", help="SQLite graph file.")
    mark_parser.add_argument(
        "--name", required=True,
        help="Exact document name to mark duplicate.")
    mark_parser.add_argument(
        "--canonical", required=True,
        help="Exact document name of the surviving canonical edition.")
    mark_parser.add_argument(
        "--reason", default="",
        help="Why this duplicate was marked (stored and logged).")
    mark_parser.set_defaults(handler=_cmd_mark_duplicate)

    unmark_parser = commands.add_parser(
        "unmark-duplicate",
        help="Remove the duplicate mark (idempotent, audited).")
    unmark_parser.add_argument("store_path", help="SQLite graph file.")
    unmark_parser.add_argument(
        "--name", required=True,
        help="Exact document name whose duplicate mark is removed.")
    unmark_parser.set_defaults(handler=_cmd_unmark_duplicate)

    # Пометки листов 0.2 (пересмотр 29.10.2026): needs_rescan — исключён
    # из веток поиска до перескана; is_service — служебная страница.
    rescan_mark_parser = commands.add_parser(
        "mark-rescan",
        help="Mark a sheet as bad OCR, exclude from search branches.")
    rescan_mark_parser.add_argument("store_path", help="SQLite graph file.")
    rescan_mark_parser.add_argument(
        "--document", required=True, metavar="ИМЯ",
        help="Exact document name (as stored in pages).")
    rescan_mark_parser.add_argument(
        "--page", required=True, type=int, metavar="N",
        help="Sheet number to mark.")
    rescan_mark_parser.add_argument(
        "--reason", default="",
        help="Why the sheet is marked (stored and logged).")
    rescan_mark_parser.set_defaults(handler=_cmd_mark_rescan)

    rescan_unmark_parser = commands.add_parser(
        "unmark-rescan",
        help="Remove the needs_rescan mark (idempotent, audited).")
    rescan_unmark_parser.add_argument("store_path", help="SQLite graph file.")
    rescan_unmark_parser.add_argument(
        "--document", required=True, metavar="ИМЯ",
        help="Exact document name.")
    rescan_unmark_parser.add_argument(
        "--page", required=True, type=int, metavar="N",
        help="Sheet number to unmark.")
    rescan_unmark_parser.add_argument(
        "--reason", default="",
        help="Why the mark is removed (appended to the 'manual: снято' "
             "reason, protecting from auto re-marking).")
    rescan_unmark_parser.set_defaults(handler=_cmd_unmark_rescan)

    service_mark_parser = commands.add_parser(
        "mark-service",
        help="Mark a sheet service page (stamp/divider list, audited).")
    service_mark_parser.add_argument("store_path", help="SQLite graph file.")
    service_mark_parser.add_argument(
        "--document", required=True, metavar="ИМЯ",
        help="Exact document name (as stored in pages).")
    service_mark_parser.add_argument(
        "--page", required=True, type=int, metavar="N",
        help="Sheet number to mark.")
    service_mark_parser.add_argument(
        "--reason", default="",
        help="Why the sheet is marked (stored and logged).")
    service_mark_parser.set_defaults(handler=_cmd_mark_service)

    service_unmark_parser = commands.add_parser(
        "unmark-service",
        help="Remove the is_service mark (idempotent, audited).")
    service_unmark_parser.add_argument("store_path", help="SQLite graph file.")
    service_unmark_parser.add_argument(
        "--document", required=True, metavar="ИМЯ",
        help="Exact document name.")
    service_unmark_parser.add_argument(
        "--page", required=True, type=int, metavar="N",
        help="Sheet number to unmark.")
    service_unmark_parser.add_argument(
        "--reason", default="",
        help="Why the mark is removed (appended to the 'manual: снято' "
             "reason, protecting from auto re-marking).")
    service_unmark_parser.set_defaults(handler=_cmd_unmark_service)

    # Разовая авто-разметка готовой базы (0.2а, шаг приёмки 29.10): правила
    # те же, что при build; manual:* неприкосновенны; аудит в garbage.log.
    flags_auto_parser = commands.add_parser(
        "mark-flags-auto",
        help="Re-run 0.2 auto flagging over an existing store (idempotent).")
    flags_auto_parser.add_argument("store_path", help="SQLite graph file.")
    flags_auto_parser.set_defaults(handler=_cmd_mark_flags_auto)

    # Ф0.3б: слои и применимость документов (таблица documents, v6).
    docs_list_parser = commands.add_parser(
        "docs-list",
        help="List documents with layer/applicability fields (Ф0.3б).")
    docs_list_parser.add_argument("store_path", help="SQLite graph file.")
    docs_list_parser.set_defaults(handler=_cmd_docs_list)

    docs_fill_parser = commands.add_parser(
        "docs-fill",
        help="Idempotently fill missing rows of documents (Ф0.3б).")
    docs_fill_parser.add_argument("store_path", help="SQLite graph file.")
    docs_fill_parser.set_defaults(handler=_cmd_docs_fill)

    docs_set_parser = commands.add_parser(
        "docs-set",
        help="Manual edit of a documents row (audited, Ф0.3б).")
    docs_set_parser.add_argument("store_path", help="SQLite graph file.")
    docs_set_parser.add_argument(
        "--document", required=True, metavar="ИМЯ",
        help="Exact document name (as stored in pages).")
    docs_set_parser.add_argument(
        "--layer", choices=("base", "supplement", "change", "unknown"),
        default=None, help="Document layer.")
    docs_set_parser.add_argument(
        "--serials", default=None, metavar="СПИСОК",
        help="Applicable serials, comma-separated ('' = all).")
    docs_set_parser.add_argument(
        "--scope", choices=("all", "serials", "equipment"), default=None,
        help="Applicability scope.")
    docs_set_parser.add_argument(
        "--target", default=None, metavar="ЦЕЛЬ",
        help="What this supplement targets (РТЭ/РО/комплект).")
    docs_set_parser.add_argument(
        "--notes", default=None, help="Free-form note (audited).")
    docs_set_parser.set_defaults(handler=_cmd_docs_set)

    docs_unset_parser = commands.add_parser(
        "docs-unset",
        help="Revert a documents row to auto-computed values (Ф0.3б).")
    docs_unset_parser.add_argument("store_path", help="SQLite graph file.")
    docs_unset_parser.add_argument(
        "--document", required=True, metavar="ИМЯ",
        help="Exact document name.")
    docs_unset_parser.set_defaults(handler=_cmd_docs_unset)

    # Ф1.0: эмбеддинг-индекс готовой базы (офлайн, после
    # scripts\fetch_models.ps1).
    emb_parser = commands.add_parser(
        "emb-index",
        help="Build/rebuild the per-page chunk embedding index.")
    emb_parser.add_argument("store_path", help="SQLite graph file.")
    emb_parser.add_argument(
        "--chunk-size", dest="chunk_size", type=int, default=None,
        metavar="N",
        help="Chunk size in characters (default: 600).")
    emb_parser.add_argument(
        "--rebuild", action="store_true",
        help="Re-encode every sheet, ignoring the previous index.")
    emb_parser.set_defaults(handler=_cmd_emb_index)

    # Ф2.11: сводка журнала промахов (feedback.jsonl рядом с базой).
    feedback_list_parser = commands.add_parser(
        "feedback-list",
        help="Summary of the misses journal (feedback.jsonl).")
    feedback_list_parser.add_argument(
        "store_path", help="SQLite graph file.")
    feedback_list_parser.add_argument(
        "--json", dest="as_json", action="store_true",
        help="Print the summary as JSON.")
    feedback_list_parser.set_defaults(handler=_cmd_feedback_list)

    # Ф1.11: чистка поискового текста — переиндексация pages_fts из
    # pages.text (без OCR и векторов; pages.text и verify не трогаются).
    reindex_text_parser = commands.add_parser(
        "reindex-text",
        help="Rebuild the FTS search text from pages.text (Ф1.11).")
    reindex_text_parser.add_argument(
        "store_path", help="SQLite graph file.")
    reindex_text_parser.set_defaults(handler=_cmd_reindex_text)

    # Ф1.23а: чанковый FTS-индекс для третьего канала слияния.
    chunk_index_parser = commands.add_parser(
        "chunk-index",
        help="Rebuild the chunk FTS index (chunks_fts) for the "
             "chunk search channel (Ф1.23а).")
    chunk_index_parser.add_argument(
        "store_path", help="SQLite graph file.")
    chunk_index_parser.set_defaults(handler=_cmd_chunk_index)

    args = parser.parse_args(argv)
    return args.handler(args)
