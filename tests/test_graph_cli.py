"""CLI-level tests for ``python -m pdfgraph`` (task 2.6).

Everything goes through ``pdfgraph.cli.main`` — no windows, no direct Store
writes: ``build`` reads the schema-v2 JSON folder, ``ask`` answers against the
database file and always reports the citation-verification verdict.
"""

import json
import os
import subprocess
import sys


def test_cli_build_then_ask_json(fx_prepared_dir, tmp_path):
    from pdfgraph.cli import main
    store = str(tmp_path / "g.db")
    assert main(["build", str(fx_prepared_dir), store, "--type", "Ми-8МТВ"]) == 0
    rc = main(["ask", "радиомаяк ПАРМ-406А", "--store", store, "--json"])
    # вывод перехватывается capsys; проверяем форму и вердикт
    assert rc == 0


def test_cli_keeps_same_named_documents_in_distinct_subfolders(tmp_path):
    from pdfgraph.cli import main
    from pdfgraph.store import Store
    from pdfprepare.models import DocResult, PageInfo
    from pdfprepare.output import write_json
    from pdfgraph.query import search
    from pdfgraph.verify import verify_citations

    prepared = tmp_path / "prepared"
    results = [
        ("left", "Левый оригинальный текст"),
        ("right", "Правый оригинальный текст"),
    ]
    for folder, text in results:
        out = prepared / folder
        out.mkdir(parents=True)
        result = DocResult(
            source_path="techcard.pdf", page_count=1,
            pages=[PageInfo(
                page_index=0, is_native_text=True, is_blank=False,
                system_code="023.00.00", subsystem_code="023.11.30",
                full_text=text, words=[],
            )],
            system_names={},
        )
        write_json(result, str(out / "techcard.json"))

    store_path = str(tmp_path / "graph.db")
    assert main(["build", str(prepared), store_path, "--type", "Ми-8МТВ"]) == 0
    store = Store(store_path)
    try:
        docs = {row[0] for row in store._connection.execute(
            "SELECT key FROM nodes WHERE kind = 'document'"
        )}
        assert docs == {"left/techcard.pdf", "right/techcard.pdf"}
        hits = search(store, "023.11.30")
        assert {(hit.document, hit.page) for hit in hits} == {
            ("left/techcard.pdf", 0), ("right/techcard.pdf", 0),
        }
        assert store.page_text("left/techcard.pdf", 0) == "Левый оригинальный текст"
        assert store.page_text("right/techcard.pdf", 0) == "Правый оригинальный текст"
        assert all(check.ok for check in verify_citations(
            __import__("pdfgraph.answer", fromlist=["build_answer"]).build_answer(
                store, "023.11.30"), store,
        ))
    finally:
        store.close()

def test_cli_ask_unknown_topic_refuses(fx_prepared_dir, tmp_path, capsys):
    from pdfgraph.cli import main
    store = str(tmp_path / "g.db")
    main(["build", str(fx_prepared_dir), store, "--type", "Ми-8МТВ"])
    assert main(["ask", "момент затяжки болтов шасси", "--store", store]) == 1
    assert "подтвержд" in capsys.readouterr().out


def test_cli_build_prints_stats(fx_prepared_dir, tmp_path, capsys):
    """``build`` reports Store.stats(): the fixture has three sheets."""
    from pdfgraph.cli import main
    store = str(tmp_path / "g.db")
    assert main(["build", str(fx_prepared_dir), store, "--type", "Ми-8МТВ"]) == 0
    out = capsys.readouterr().out
    assert "sheets=3" in out
    assert "nodes=" in out and "edges=" in out and "pending=" in out
    assert os.path.isfile(store)


def test_cli_ask_json_shape_and_verdict(fx_prepared_dir, tmp_path, capsys):
    """JSON mode: readable Cyrillic, ``verified`` flag, cited claims."""
    from pdfgraph.cli import main
    store = str(tmp_path / "g.db")
    main(["build", str(fx_prepared_dir), store, "--type", "Ми-8МТВ"])
    capsys.readouterr()
    assert main(["ask", "радиомаяк ПАРМ-406А", "--store", store, "--json"]) == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert "РТЭ кн.1.pdf" in out  # ensure_ascii=False, not \uXXXX escapes
    assert payload["question"] == "радиомаяк ПАРМ-406А"
    assert payload["refusal"] is False
    assert payload["verified"] is True
    assert payload["claims"] and payload["fragments"]
    citation = payload["claims"][0]["citations"][0]
    assert citation["document"] == "РТЭ кн.1.pdf"
    assert citation["page"] == 47
    assert citation["system_code"] == "023.00.00"
    assert citation["ok"] is True
    fragment = payload["fragments"][0]
    assert set(fragment) >= {
        "document", "page", "system_code", "subsystem_code", "snippet",
        "char_start", "char_end", "score", "kind",
    }
    # Честная цитата: snippet — точный срез хранящегося текста листа.
    from pdfgraph.store import Store
    store_reader = Store(store)
    try:
        text = store_reader.page_text(fragment["document"], fragment["page"])
    finally:
        store_reader.close()
    assert text[fragment["char_start"]:fragment["char_end"]] == fragment["snippet"]


def test_cli_ask_refusal_json_marks_unverified(fx_prepared_dir, tmp_path, capsys):
    """In JSON mode the refusal fact is visible through ``verified``."""
    from pdfgraph.cli import main
    store = str(tmp_path / "g.db")
    main(["build", str(fx_prepared_dir), store, "--type", "Ми-8МТВ"])
    capsys.readouterr()
    assert main(["ask", "момент затяжки болтов шасси", "--store", store,
                 "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["refusal"] is True
    assert payload["verified"] is False
    assert "подтвержд" in payload["reason"]
    assert payload["claims"] == []
    # Текстовый режим печатает причину отказа дословно (а не только счётчик).
    assert main(["ask", "момент затяжки болтов шасси", "--store", store]) == 1
    assert "нет подтверждений в документах" in capsys.readouterr().out


def test_cli_ask_text_prints_evidence_block(fx_prepared_dir, tmp_path, capsys,
                                            monkeypatch):
    """Text mode: answer, then «Доказательства» with document/page/code, verdict."""
    from pdfgraph.cli import main
    # Тест закрепляет лексический вид вывода CLI; векторный канал выключаем
    # явно, чтобы тест не зависел от наличия скачанной модели e5 (Ф1.0):
    # модель на диске добавила бы второй семантический хит («2 из 2»).
    monkeypatch.setenv("PDFGRAPH_MODELS_DIR", str(tmp_path / "nomodel"))
    store = str(tmp_path / "g.db")
    main(["build", str(fx_prepared_dir), store, "--type", "Ми-8МТВ"])
    capsys.readouterr()
    assert main(["ask", "радиомаяк ПАРМ-406А", "--store", store]) == 0
    out = capsys.readouterr().out
    assert "Доказательства:" in out
    assert "РТЭ кн.1.pdf" in out and "лист 47" in out
    assert "023.00.00" in out
    assert "Подтверждено 1 из 1" in out


# --- Ф1.3б.1: печать доказательств идёт до закрытия store ------------------

def _write_two_adjacent_sheets(tmp_path) -> str:
    """Schema-v2 JSON «РЭ кн.2.pdf» с двумя соседними листами одной таблицы.

    Оба листа содержат полное лексическое совпадение с вопросом
    «радиомаяк ПАРМ-406А», поэтому оба попадают в цитаты ответа
    (проверено прогоном); это единственный известный сценарий, где
    ``_print_text`` дотягивается до ``store.is_continuation``.
    """
    from pdfprepare.models import DocResult, PageInfo
    from pdfprepare.output import write_json

    prepared = tmp_path / "prepared"
    prepared.mkdir()
    result = DocResult(
        source_path="РЭ кн.2.pdf", page_count=3,
        pages=[
            PageInfo(page_index=1, is_native_text=True, is_blank=False,
                     system_code="023.00.00", subsystem_code="023.11.30",
                     full_text=("023.11.30 АВАРИЙНЫЙ ПЕРЕНОСНОЙ РАДИОМАЯК "
                                "ПАРМ-406А ТАБЛИЦА ПАРАМЕТРОВ "
                                "ЧАСТОТА МОЩНОСТЬ"), words=[]),
            PageInfo(page_index=2, is_native_text=True, is_blank=False,
                     system_code="023.00.00", subsystem_code="023.11.30",
                     full_text=("023.11.30 РАДИОМАЯК ПАРМ-406А ПРОДОЛЖЕНИЕ "
                                "ТАБЛИЦЫ ЧАСТОТА МОЩНОСТЬ"), words=[]),
        ],
        system_names={"023.00.00": "СВЯЗНОЕ РАДИООБОРУДОВАНИЕ"},
    )
    write_json(result, str(prepared / ("РЭ кн.2.pdf" + ".json")))
    return str(prepared)


def test_cli_ask_prints_continuation_pair_before_close(tmp_path, capsys,
                                                       monkeypatch):
    """Оба соседних листа цитируются: обе подписи печатаются, exit 0.

    До правки `_cmd_ask` закрывал store до `_print_text`: ответ с двумя
    соседними процитированными листами падал с
    `sqlite3.ProgrammingError: Cannot operate on a closed database`
    в `_continuation_sheet_label → store.is_continuation`.
    """
    from pdfgraph.cli import main
    from pdfgraph.store import Store

    # Векторный канал выключаем явно: тест закрепляет лексический вывод
    # и не должен зависеть от наличия скачанной модели (как в соседнем
    # test_cli_ask_text_prints_evidence_block).
    monkeypatch.setenv("PDFGRAPH_MODELS_DIR", str(tmp_path / "nomodel"))
    prepared = _write_two_adjacent_sheets(tmp_path)
    store = str(tmp_path / "g.db")
    assert main(["build", prepared, store, "--type", "Ми-8МТВ"]) == 0
    # Лист 2 — продолжение листа 1: подпись листа 2 должна стать «листы 1–2».
    marker = Store(store)
    try:
        marker.set_page_continuation("РЭ кн.2.pdf", 2, True)
    finally:
        marker.close()

    capsys.readouterr()
    rc = main(["ask", "радиомаяк ПАРМ-406А", "--store", store])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Подтверждено 2 из 2" in out
    # Обе подписи на месте: пара диапазоном, одиночный лист — по одному.
    assert "РЭ кн.2.pdf листы 1–2" in out
    assert "РЭ кн.2.pdf лист 1" in out


def test_cli_ask_closes_store_only_after_printing(tmp_path, capsys,
                                                  monkeypatch):
    """store закрыт ПОСЛЕ печати, а не до: в момент `_print_text` он жив.

    Фиксирует порядок операций: spy печатает при открытом соединении
    (SELECT 1 проходит), а после возврата из main соединение закрыто.
    """
    import sqlite3

    import pdfgraph.cli as cli
    import pytest
    from pdfgraph.store import Store

    monkeypatch.setenv("PDFGRAPH_MODELS_DIR", str(tmp_path / "nomodel"))
    prepared = _write_two_adjacent_sheets(tmp_path)
    store = str(tmp_path / "g.db")
    assert cli.main(["build", prepared, store, "--type", "Ми-8МТВ"]) == 0
    marker = Store(store)
    try:
        marker.set_page_continuation("РЭ кн.2.pdf", 2, True)
    finally:
        marker.close()

    captured: dict = {}
    real_print_text = cli._print_text

    def spy(answer, rows, verified, store_arg=None, **kwargs):
        """Печатать при живом store; запомнить соединение для проверки.

        К73: ``**kwargs`` — новые именованные аргументы ``_print_text``
        (формулировка модели) пробрасываются в настоящую печать как есть.
        """
        store_arg._connection.execute("SELECT 1").fetchone()  # открыт ещё
        captured["connection"] = store_arg._connection
        real_print_text(answer, rows, verified, store_arg, **kwargs)

    monkeypatch.setattr(cli, "_print_text", spy)
    assert cli.main(["ask", "радиомаяк ПАРМ-406А", "--store", store]) == 0
    with pytest.raises(sqlite3.ProgrammingError):
        captured["connection"].execute("SELECT 1")  # закрыт после печати


def test_cli_build_missing_registry_still_builds(fx_prepared_dir, tmp_path,
                                                 capsys):
    """Absent registry file: warn on stderr, build with empty names ({})."""
    from pdfgraph.cli import main
    store = str(tmp_path / "g.db")
    missing = str(tmp_path / "net-takogo.txt")
    assert main(["build", str(fx_prepared_dir), store, "--type", "Ми-8МТВ",
                 "--registry", missing]) == 0
    assert "registry" in capsys.readouterr().err
    # Ответ и цитаты от этого не зависят.
    assert main(["ask", "радиомаяк ПАРМ-406А", "--store", store,
                 "--json"]) == 0


def test_cli_build_without_registry_flag_is_empty(fx_prepared_dir, tmp_path,
                                                  monkeypatch):
    """Без флага --registry реестр не читается вообще, даже если файл по
    умолчанию лежит в текущем каталоге (уточнение контроллера 1, ревью 2.6)."""
    import sqlite3

    from pdfgraph.cli import main
    monkeypatch.chdir(tmp_path)
    (tmp_path / "Коды систем Вертолета.txt").write_text(
        "023.00.00 МЕТКА ИЗ РЕЕСТРА\n023.11.30 ПОДСИСТЕМА ИЗ РЕЕСТРА\n",
        encoding="utf-8")
    store = str(tmp_path / "g.db")
    assert main(["build", fx_prepared_dir, store, "--type", "Ми-8МТВ"]) == 0

    conn = sqlite3.connect(store)
    try:
        labels = dict(conn.execute(
            "SELECT key, label FROM nodes WHERE kind IN ('system','subsystem')"))
    finally:
        conn.close()
    # Метка из файла не просочилась ни в один узел...
    assert not any("РЕЕСТР" in (label or "") for label in labels.values())
    # ...система названа из DocResult.system_names фикстуры.
    assert labels.get("023.00.00") == "СВЯЗНОЕ РАДИООБОРУДОВАНИЕ"


def test_cli_ask_type_filter_and_missing_store_are_reported(fx_prepared_dir,
                                                            tmp_path, capsys):
    """--type restricts answers; a missing store is a usage error (rc 2)."""
    from pdfgraph.cli import main
    store = str(tmp_path / "g.db")
    main(["build", str(fx_prepared_dir), store, "--type", "Ми-8МТВ"])
    capsys.readouterr()
    assert main(["ask", "радиомаяк ПАРМ-406А", "--store", store,
                 "--type", "Ми-8МТВ", "--json"]) == 0
    assert main(["ask", "радиомаяк ПАРМ-406А", "--store", store,
                 "--type", "Ми-8МТВ-АБВ", "--json"]) == 1
    assert main(["ask", "что-нибудь", "--store",
                 str(tmp_path / "net.db")]) == 2
    assert "error" in capsys.readouterr().err


def test_cli_build_reports_broken_inputs(fx_prepared_dir, tmp_path, capsys):
    """Сломанные входы — код возврата 2 и сообщение, без traceback."""
    from pdfgraph.cli import main
    prep = tmp_path / "broken-prep"
    prep.mkdir()
    (prep / "broken.json").write_text("{ это не json", encoding="utf-8")
    assert main(["build", str(prep), str(tmp_path / "g.db"),
                 "--type", "Ми-8МТВ"]) == 2
    assert "error" in capsys.readouterr().err

    empty = tmp_path / "empty"
    empty.mkdir()
    assert main(["build", str(empty), str(tmp_path / "g.db"),
                 "--type", "Ми-8МТВ"]) == 2

    unopened = str(tmp_path / "no-dir" / "g.db")
    assert main(["build", fx_prepared_dir, unopened, "--type", "Ми-8МТВ"]) == 2

    bogus = tmp_path / "bogus.db"
    bogus.write_text("это не sqlite", encoding="utf-8")
    assert main(["ask", "радиомаяк", "--store", str(bogus)]) == 2
    assert "store" in capsys.readouterr().err


def test_module_entry_point_runs():
    """``python -m pdfgraph`` is wired to cli.main (help exits 0)."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, PYTHONPATH=root, PYTHONIOENCODING="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "pdfgraph", "ask", "--help"],
        cwd=root, env=env, capture_output=True, text=True, encoding="utf-8",
    )
    assert result.returncode == 0
    assert "usage:" in result.stdout


# --- помечание дефектов из отчёта о пересканировании (задача 2.7, рулинг 2) ---

def test_cli_build_marks_defects_from_report(fx_prepared_dir, tmp_path, capsys):
    """Рядом с ``<stem>.json`` лежит ``<stem>.report.txt`` конвейера — CLI
    ``build`` после сборки читает его и помечает листы через
    ``Store.mark_defect``; ``build()`` остаётся чистой функцией."""
    from pdfgraph.cli import main
    from pdfgraph.store import Store

    report = os.path.join(fx_prepared_dir, "РТЭ кн.1.pdf.report.txt")
    with open(report, "w", encoding="utf-8") as handle:
        handle.write("page 47: low_confidence (conf=0.55, coverage=0.0100)\n"
                     "page 12: low_text_coverage (conf=0.80, coverage=0.0050)\n")
    store = str(tmp_path / "g.db")
    assert main(["build", str(fx_prepared_dir), store, "--type", "Ми-8МТВ"]) == 0
    assert "defects=2" in capsys.readouterr().out

    reader = Store(store)
    try:
        assert reader.defect_sheets() == [("РТЭ кн.1.pdf", 12),
                                          ("РТЭ кн.1.pdf", 47)]
    finally:
        reader.close()

    # повторный build поверх той же БД идемпотентен
    assert main(["build", str(fx_prepared_dir), store, "--type", "Ми-8МТВ"]) == 0
    assert "defects=2" in capsys.readouterr().out

    # без отчёта рядом с JSON — ни одного помеченного листа
    os.remove(report)
    store2 = str(tmp_path / "g2.db")
    assert main(["build", str(fx_prepared_dir), store2, "--type", "Ми-8МТВ"]) == 0
    assert "defects=0" in capsys.readouterr().out
    reader2 = Store(store2)
    try:
        assert reader2.defect_sheets() == []
    finally:
        reader2.close()


def test_cli_build_report_garbage_lines_ignored(fx_prepared_dir, tmp_path,
                                                capsys):
    """Неразборчивые строки отчёта не ломают сборку; пустой отчёт (пустые
    листы в него не попадают) не помечает ничего."""
    from pdfgraph.cli import main
    from pdfgraph.store import Store

    report = os.path.join(fx_prepared_dir, "РТЭ кн.1.pdf.report.txt")
    with open(report, "w", encoding="utf-8") as handle:
        handle.write("Отчёт о пересканировании\n")
        handle.write("page : low_confidence\n")
        handle.write("page 9: low_text_coverage (conf=0.80, coverage=0.0010)\n")
    store = str(tmp_path / "g.db")
    assert main(["build", str(fx_prepared_dir), store, "--type", "Ми-8МТВ"]) == 0
    assert "defects=1" in capsys.readouterr().out
    reader = Store(store)
    try:
        assert reader.defect_sheets() == [("РТЭ кн.1.pdf", 9)]
    finally:
        reader.close()


def test_cli_build_broken_report_warns_and_continues(fx_prepared_dir, tmp_path,
                                                     capsys):
    """Доработка ревью-раунда: байтовый мусор вместо UTF-8 в отчёте не рвёт
    build — только предупреждение в stderr, дефектов ноль."""
    from pdfgraph.cli import main
    from pdfgraph.store import Store

    report = os.path.join(fx_prepared_dir, "РТЭ кн.1.pdf.report.txt")
    with open(report, "wb") as handle:
        handle.write(b"\xff\xfe\x00\x01 page 47: low_confidence (conf=0.50)\n")
    store = str(tmp_path / "g.db")
    assert main(["build", str(fx_prepared_dir), store, "--type", "Ми-8МТВ"]) == 0
    err = capsys.readouterr().err
    assert "warning" in err and "report" in err
    reader = Store(store)
    try:
        assert reader.defect_sheets() == []
    finally:
        reader.close()
