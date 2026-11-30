# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec: one-folder Windows build of the knowledge graph (task 3.3,
third exe added in task 4.1).

Build from the repository root with:

    <venv>/Scripts/python.exe -m PyInstaller pdfgraph.spec

which produces one portable folder ``dist/pdfgraph/`` carrying three
executables over one shared ``_internal`` payload (interpreter, SQLite,
PyQt5, PyMuPDF, Pillow/numpy, Tesseract + rus/eng tessdata; the builder
chain additionally pulls OpenCV/``cv2`` and ``pytesseract`` — since 4.0 the
builder entry is analysed, so the pdfprepare OCR stack ships inside):

* ``pdfgraph.exe``        — windowed answer UI (``pdfgraph/gui/app.py``:main,
  console=False, double-click launch);
* ``pdfgraph-cli.exe``    — console build/ask commands (``pdfgraph/__main__.py``,
  console=True, subcommands from task 2.6);
* ``pdfgraph-builder.exe``— windowed PDF -> OCR -> graph builder
  (``pdfgraph/gui/builder_window.py``:main, console=False, task 4.1).

The PyInstaller bootloader executes *every* entry script present in an
executable's archive, so although one ``Analysis`` feeds all three ``EXE``
targets, each EXE is handed only its own program script plus the shared
runtime hooks (see ``_scripts_without``). One ``COLLECT`` merges the three
targets into a single folder with one shared ``_internal`` — PyInstaller
does not duplicate the payload per target.
"""

import os
import re

#: Repository root (directory containing this spec and the pdfgraph package).
_ROOT = os.path.abspath(SPECPATH)

#: PyQt5 подставляет ``PyQt5\Qt5\bin`` в ``PATH`` при импорте (в Analysis-
#: подпроцессе тоже) — а там лежит CRT 14.26 от 2020 года. Windows ищет CRT
#: через PATH раньше System32, поэтому ``onnxruntime.dll`` (2026) получает
#: рядом старый ``msvcp140`` и падает с access violation. Файлы переименованы
#: один раз вручную; список нужен только для исключения из бандла, чтобы
#: сборка не несла старую CRT рядом с новыми пакетами.
_CRT_RE = re.compile(r"^(vcruntime140|vcruntime140_1|msvcp140|msvcp140_1|"
                     r"msvcp140_2|concrt140)\.dll$", re.IGNORECASE)

#: Windowed entry point (pdfgraph.gui.app:main behind ``__main__`` guard).
_GUI_ENTRY = os.path.join(_ROOT, "pdfgraph", "gui", "app.py")

#: Console entry point (pdfgraph.cli:main over sys.argv).
_CLI_ENTRY = os.path.join(_ROOT, "pdfgraph", "__main__.py")

#: Builder entry point (pdfgraph.gui.builder_window:main behind ``__main__``).
_BUILDER_ENTRY = os.path.join(_ROOT, "pdfgraph", "gui", "builder_window.py")

a = Analysis(
    [_GUI_ENTRY, _CLI_ENTRY, _BUILDER_ENTRY],
    pathex=[_ROOT],
    binaries=[],
    datas=[(os.path.join(_ROOT, "pdfprepare", "tesseract"), "tesseract")],
    hiddenimports=["pdfgraph.gui.builder_window"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)


def _scripts_without(*entry_scripts):
    """``a.scripts`` minus the given program scripts.

    ``Analysis`` stores runtime hooks and program scripts in one TOC; a
    frozen bootloader runs all bundled PYSOURCE entries in order. Keep the
    shared hooks (and OPTION rows) for every EXE but drop the entry script
    belonging to the *other* executable.
    """
    drop = {os.path.normcase(os.path.normpath(p)) for p in entry_scripts}
    return [entry for entry in a.scripts
            if not entry[1]
            or os.path.normcase(os.path.normpath(entry[1])) not in drop]


def _drop_bundled_crt(binaries):
    """Убрать CRT из ``PyQt5\\Qt5\\bin`` из payload (см. :data:`_CRT_RE`).

    Пакет ``PyQt5-Qt5`` приносит msvcp140/vcruntime140 версии 14.26; рядом с
    ``capi\\onnxruntime.dll`` такая пара падает на импорте. Системные CRT
    новее и уже загружены интерпретатором, поэтому берём их из System32.
    Возвращает новый TOC без изменений остальных записей.
    """
    kept = []
    dropped = []
    for entry in binaries:
        source = entry[1] if len(entry) > 1 else ""
        if source and _CRT_RE.match(os.path.basename(source)):
            dropped.append(source)
        else:
            kept.append(entry)
    if dropped:
        print(f"[pdfgraph.spec] исключены старые CRT из бандла: "
              f"{', '.join(sorted(os.path.basename(p) for p in dropped))}")
    return kept


a.binaries = _drop_bundled_crt(a.binaries)


pyz = PYZ(a.pure)

#: Bootloader-parsed interpreter option (PYTHONUTF8 env does not reach a
#: frozen app): force UTF-8 stdio so ``pdfgraph-cli.exe ask --json`` emits
#: byte-exact UTF-8 JSON for machine consumers regardless of the console
#: codepage (cp866 rendering on screen is the project's norm).
_UTF8_OPTION = [("X utf8", None, "OPTION")]

exe_gui = EXE(
    pyz,
    _scripts_without(_CLI_ENTRY, _BUILDER_ENTRY),
    _UTF8_OPTION,
    exclude_binaries=True,
    name="pdfgraph",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

exe_cli = EXE(
    pyz,
    _scripts_without(_GUI_ENTRY, _BUILDER_ENTRY),
    _UTF8_OPTION,
    exclude_binaries=True,
    name="pdfgraph-cli",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

#: Task 4.1: windowed builder — same bootloader options as the answer UI
#: (no console, no icon: the gui target has none either).
exe_builder = EXE(
    pyz,
    _scripts_without(_GUI_ENTRY, _CLI_ENTRY),
    _UTF8_OPTION,
    exclude_binaries=True,
    name="pdfgraph-builder",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe_gui,
    exe_cli,
    exe_builder,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="pdfgraph",
)
