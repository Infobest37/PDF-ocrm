# -*- coding: utf-8 -*-
"""К-33: веб не печатает «Нормы на листе не нашёл» там, где ответ есть.

Дефекты отображения (замер по коду, 23.11.2026):
- `web/static/app.js:194` печатает «Нормы на листе не нашёл. Ближайшие
  листы — ниже.» для ЛЮБОГО `value_display` с пустыми `items`, даже когда
  на листе есть ответ, а состояние `mention` уже объяснено;
- соседние листы выводятся без имени книги и без группировки, поэтому
  читаются как «рядом в той же книге»;
- `doc_layer = unknown` показывается как «слой не определён» без
  пояснения, что это отсутствие данных в базе.

Контракты:
- пометку для `mention` готовит сервер (`humanize._mention_note`) и
  передаёт полем `mention_note`; клиент печатает её как есть;
- «Нормы на листе не нашёл» остаётся ТОЛЬКО когда пометки нет и ответа
  на листе действительно нет;
- сосед несёт имя книги, список группируется по книге;
- `unknown` читается как «слой в базе не указан».
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

APP_JS = REPO_ROOT / "pdfgraph" / "web" / "static" / "app.js"


def _script() -> str:
    return APP_JS.read_text(encoding="utf-8")


def test_mention_note_comes_from_server_not_hardcoded_text():
    """К-33: клиент печатает пометку сервера, а не «нормы не нашёл».

    Пометка приходит полем `param_norm_missing` (её заполняет
    `_value_leader_state` → `_mention_note`, `pdfgraph/answer.py:1673`).
    """
    script = _script()
    assert "const honest = payload.param_norm_missing;" in script, (
        "пометка сервера не используется в app.js")
    assert "honest\n        ? honest" in script or "? honest" in script, (
        "фраза «Нормы на листе не нашёл» печатается без опоры на пометку")


def test_neighbors_carry_book_name_and_are_grouped():
    """К-33: подпись соседа несёт книгу; список сгруппирован по книге."""
    script = _script()
    assert "neighborsByDocument" in script or "groupNeighbors" in script, (
        "соседи не группируются по книге")
    assert "neighbor.document" in script


def test_unknown_layer_is_explained():
    """К-33: `unknown` читается как «слой в базе не указан»."""
    script = _script()
    assert "слой в базе не указан" in script
    assert '"слой не определён"' not in script
