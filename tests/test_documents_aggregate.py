# -*- coding: utf-8 -*-
"""К-19: признак агрегата у книги — миграция 8→9 и заполнение documents.aggregate.

Проверяем ровно то, что обещает карточка: колонка появляется на старой
базе, листы и строки документов при миграции не меняются, заполнение
идёт только по явному списку имён и не затирает ручную правку.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest

from pdfgraph.documents import (
    AGGREGATE_BY_DOCUMENT,
    aggregate_of,
    fill_aggregates,
    fill_missing,
)
from pdfgraph.store import SCHEMA_VERSION, Store

TV3_K1 = "Двигатель ТВ3-117 078.00.5700 РЭ1 книга_1 (изм. от 05.03.2026).pdf"
TV3_K2 = "Двигатель ТВ3-117 078.00.5700 РЭ1 книга_2 (изм. от 17.09.2024).pdf"
TV3_K3 = ("Двигатель ТВ3-117 078.00.5700-04 РЭ книга 3 "
          "(изм. от 17.09.2024).sanitized.pdf")
TV3_KD = "Двигатель ТВ3-117 Каталог 078.00.5700 КДЭ (изд. 22.01.2024).pdf"
AI9_RE = ("Вспомогательной силовой установки РЭ и ТО АИ-9В (изм. 10 от "
          "31.05.2018).pdf")
AI9_KD = "Каталог Вспомогательной силовой установки АИ-9В (изд. 11.12.1980).pdf"
SAFIR_04 = ("Вспомогательной силовой установки Safir PG 05-04 (изм. 9 от "
            "10.01.2020).pdf")
SAFIR_01 = ("Вспомогательной силовой установки SafirPG 05-01 (изм. 11 от "
            "13.12.2018).pdf")
PLANER = ("Руководство по технической эксплуатации РТЭ Ми-8МТВ-1 кн. 1 "
          "(изм. от 11.04.2025).pdf")
REDUCTOR = "Редуктор ВР-14_7871 РЭ (изм. 17 от 10.09.2021).pdf"

ENGINE_BOOKS = {
    TV3_K1: "ТВ3-117",
    TV3_K2: "ТВ3-117",
    TV3_K3: "ТВ3-117",
    TV3_KD: "ТВ3-117",
    AI9_RE: "АИ-9В",
    AI9_KD: "АИ-9В",
    SAFIR_04: "SAFIR",
    SAFIR_01: "SAFIR",
}


def make_store(tmp_path, documents=()) -> Store:
    """Store с листами-заглушками перечисленных документов."""
    store = Store(str(tmp_path / "graph.db"))
    for index, document in enumerate(documents, start=1):
        store.upsert_page(document, 1, "Ми-8МТВ", "023.00.00", "",
                          f"ТЕКСТ {index}", f"текст {index}")
    return store


def value(store: Store, document: str) -> str | None:
    """Текущее значение documents.aggregate (None, если строки нет)."""
    row = store._connection.execute(
        "SELECT aggregate FROM documents WHERE document = ?",
        (document,)).fetchone()
    return None if row is None else row[0]


# --- Миграция ---------------------------------------------------------------


def test_schema_has_aggregate_column(tmp_path):
    """Store v9: колонка aggregate есть у documents, версия схемы — 9."""
    store = make_store(tmp_path)
    try:
        columns = {row[1] for row in store._connection.execute(
            "PRAGMA table_info(documents)")}
        assert "aggregate" in columns
        version = int(store._connection.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()[0])
        assert version == SCHEMA_VERSION == 9
    finally:
        store.close()


def test_migration_adds_column_without_touching_counts(tmp_path):
    """База без колонки (v8): миграция добавляет её, листы и строки не меняются."""
    if sqlite3.sqlite_version_info < (3, 35, 0):
        pytest.skip("DROP COLUMN требует SQLite 3.35+")
    path = str(tmp_path / "graph.db")
    store = make_store(tmp_path, [TV3_K1, PLANER])
    try:
        fill_missing(store)
        before_pages = store._connection.execute(
            "SELECT COUNT(*) FROM pages").fetchone()[0]
        before_docs = store._connection.execute(
            "SELECT COUNT(*) FROM documents").fetchone()[0]
        store._connection.execute("ALTER TABLE documents DROP COLUMN aggregate")
        store._connection.execute(
            "UPDATE meta SET value = '8' WHERE key = 'schema_version'")
        store._connection.commit()
    finally:
        store.close()

    reopened = Store(path)
    try:
        columns = {row[1] for row in reopened._connection.execute(
            "PRAGMA table_info(documents)")}
        assert "aggregate" in columns
        assert reopened._connection.execute(
            "SELECT COUNT(*) FROM pages").fetchone()[0] == before_pages
        assert reopened._connection.execute(
            "SELECT COUNT(*) FROM documents").fetchone()[0] == before_docs
        version = int(reopened._connection.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()[0])
        assert version == SCHEMA_VERSION
        # Старые строки получают NULL — «признак не задан», а не потеря.
        assert value(reopened, TV3_K1) is None
    finally:
        reopened.close()


# --- Заполнение --------------------------------------------------------------


def test_fill_aggregates_fills_only_listed_books(tmp_path):
    """Восемь книг двигателей/ВСУ получают признак, остальные — пусто."""
    store = make_store(tmp_path, list(ENGINE_BOOKS) + [PLANER, REDUCTOR])
    try:
        fill_missing(store)
        assert fill_aggregates(store) == len(ENGINE_BOOKS) == 8
        for document, aggregate in ENGINE_BOOKS.items():
            assert value(store, document) == aggregate
        assert value(store, PLANER) is None
        assert value(store, REDUCTOR) is None
        assert aggregate_of(store, TV3_K1) == "ТВ3-117"
        assert aggregate_of(store, PLANER) == ""
        assert aggregate_of(store, "нет такой книги.pdf") == ""
    finally:
        store.close()


def test_fill_aggregates_idempotent(tmp_path):
    """Повторный запуск ничего не меняет и возвращает 0."""
    store = make_store(tmp_path, [TV3_K1, SAFIR_01])
    try:
        fill_missing(store)
        assert fill_aggregates(store) == 2
        assert fill_aggregates(store) == 0
        assert value(store, TV3_K1) == "ТВ3-117"
        assert value(store, SAFIR_01) == "SAFIR"
    finally:
        store.close()


def test_fill_aggregates_keeps_manual_value(tmp_path):
    """Ручная правка не перезаписывается, '' = «не двигатель» тоже.

    NULL — признак не задан (заполнение вправе поставить значение);
    непустая строка и '' — решения человека, их заполнение не трогает.
    """
    store = make_store(tmp_path, [TV3_K1, AI9_RE, SAFIR_01])
    try:
        fill_missing(store)
        store._connection.execute(
            "UPDATE documents SET aggregate = 'проверено вручную' "
            "WHERE document = ?", (TV3_K1,))
        store._connection.execute(
            "UPDATE documents SET aggregate = '' WHERE document = ?",
            (AI9_RE,))
        store._connection.commit()
        assert fill_aggregates(store) == 1
        assert value(store, TV3_K1) == "проверено вручную"
        assert value(store, AI9_RE) == ""
        assert value(store, SAFIR_01) == "SAFIR"
    finally:
        store.close()


def test_fill_aggregates_skips_books_without_rows(tmp_path):
    """Книга из списка, которой нет в pages, строку documents не создаёт."""
    store = make_store(tmp_path, [TV3_K1])
    try:
        fill_missing(store)
        assert fill_aggregates(store) == 1
        count = store._connection.execute(
            "SELECT COUNT(*) FROM documents").fetchone()[0]
        assert count == 1
    finally:
        store.close()


def test_aggregate_list_covers_all_engine_books_of_the_base():
    """В списке три агрегата; имена совпадают с базой (проверка на опечатки)."""
    assert set(AGGREGATE_BY_DOCUMENT.values()) == {"ТВ3-117", "АИ-9В", "SAFIR"}
    assert sorted(AGGREGATE_BY_DOCUMENT) == sorted(ENGINE_BOOKS)


# --- CLI --------------------------------------------------------------------


def test_docs_list_shows_aggregate(tmp_path, capsys):
    """docs-list печатает признак агрегата: значение или «не задан»."""
    import argparse

    from pdfgraph.cli import _cmd_docs_list

    store = make_store(tmp_path, [TV3_K1, PLANER])
    try:
        fill_missing(store)
        fill_aggregates(store)
    finally:
        store.close()
    args = argparse.Namespace(store_path=str(tmp_path / "graph.db"))
    assert _cmd_docs_list(args) == 0
    out = capsys.readouterr().out
    assert f"- {TV3_K1}" in out
    assert "агрегат=ТВ3-117" in out
    assert "агрегат=не задан" in out


def test_docs_fill_cli_reports_aggregate(tmp_path, capsys):
    """docs-fill печатает счётчик aggregate вместе с остальными."""
    import argparse

    from pdfgraph.cli import _cmd_docs_fill

    store = make_store(tmp_path, [TV3_K1, PLANER])
    store.close()
    args = argparse.Namespace(store_path=str(tmp_path / "graph.db"))
    assert _cmd_docs_fill(args) == 0
    out = capsys.readouterr().out
    assert "filled=2" in out
    assert "aggregate=1" in out
