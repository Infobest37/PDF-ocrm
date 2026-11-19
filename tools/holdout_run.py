"""К-14: прогон замороженного holdout-набора.

Роль файла: прочитать ``tests/golden/holdout.toml``, сверить SHA256 с
закреплённым значением (решение Р5 — набор заморожен), прогнать 20
вопросов через ту же цепочку, что ``tests/golden/metrics.py``
(``build_answer`` + ``verify_citations``) на КОПИИ ``graph.db``, записать
отдельный отчёт ``reports/holdout_run.json`` и напечатать таблицу метрик.

Золотой набор (``tests/golden/questions.toml``) этим файлом не читается:
holdout считается отдельно и с эталоном разработки не смешивается.
Рабочая ``graph.db`` не открывается на запись — только копия в TEMP.

Запуск: ``venv\\Scripts\\python.exe tools\\holdout_run.py [путь_к_базе]``.
Коды завершения: 0 — прогон записан; 1 — файл набора изменён (SHA256 не
совпал с закреплённым); 2 — нет базы или файла набора.
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
HOLDOUT_PATH = REPO_ROOT / "tests" / "golden" / "holdout.toml"
STORE_PATH = REPO_ROOT / "graph.db"
REPORT_PATH = REPO_ROOT / "reports" / "holdout_run.json"

#: Заморозка набора (Р5): SHA256 содержимого ``tests/golden/holdout.toml``
#: (переводы строк приведены к LF — иначе значение зависело бы от git
#: core.autocrlf на Windows). Не совпало — набор изменили; прогон не
#: выполняется.
HOLDOUT_SHA256 = (
    "0c8140d2a365f59b8736e417bd28135051038cc57a508feed065dd3101ed7e94"
)


def _load_metrics():
    """Загрузить ``tests/golden/metrics.py`` без пакета (нет __init__)."""
    path = REPO_ROOT / "tests" / "golden" / "metrics.py"
    spec = importlib.util.spec_from_file_location("golden_metrics", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses при строковых аннотациях ищет модуль в sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def file_sha256(path: str | Path) -> str:
    """SHA256 содержимого файла; переводы строк приводятся к LF.

    В рабочем дереве Windows (``core.autocrlf = true``) тот же файл после
    свежего checkout окажется с CRLF, поэтому байтовый хэш без нормализации
    ломал бы заморозку на ровном месте.
    """
    data = Path(path).read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def main(argv: list[str] | None = None) -> int:
    """Прогон holdout: проверка заморозки, копия БД, отчёт, таблица."""
    argv = list(sys.argv[1:] if argv is None else argv)
    source = Path(argv[0]) if argv else STORE_PATH
    if not HOLDOUT_PATH.is_file():
        print(f"error: нет файла holdout: {HOLDOUT_PATH}", file=sys.stderr)
        return 2
    if not source.is_file():
        print(f"error: нет базы: {source}", file=sys.stderr)
        return 2
    actual = file_sha256(HOLDOUT_PATH)
    if actual != HOLDOUT_SHA256:
        print(f"error: holdout.toml изменён: sha256 {actual}, "
              f"закреплён {HOLDOUT_SHA256}", file=sys.stderr)
        return 1
    metrics = _load_metrics()
    questions = metrics.load_questions(HOLDOUT_PATH)
    with tempfile.TemporaryDirectory(prefix="holdout_run_") as tmp:
        store_copy = Path(tmp) / "graph.db"
        metrics.copy_store(source, store_copy)
        rows, meta = metrics.run_all(store_copy, questions)
    summary = metrics.compute_metrics(rows)
    meta = {
        **meta,
        "source_store": str(source.resolve()),
        "questions_file": str(HOLDOUT_PATH),
        "holdout_sha256": actual,
        "holdout_records": len(questions),
        "holdout_frozen": True,
    }
    report = metrics.save_report(REPORT_PATH, rows, summary, meta)
    print(metrics.render_table(rows, summary))
    print(f"Отчёт: {report}")
    return 0


if __name__ == "__main__":  # скриптовый запуск без pytest
    raise SystemExit(main())
