# Состояние проекта

Срез на 19.11.2026 (числа замеров — 19.11.2026), один срез. Заменяет `PROJECT_STATE.md`.
Среда и команды — `AGENTS.md`; правила процесса — `.clinerules`; регламент и шаблоны — `docs/PROCESS.md`; глоссарий — `docs/GLOSSARY.md`; факты для планировщика — `docs/PLANNER_BRIEF.md`; ловушки — `docs/PITFALLS.md`; история — `docs/HISTORY.md`.

## 1. Срез

| Параметр | Значение |
|---|---|
| Дата среза | 19.11.2026 |
| Последний коммит кода | `c22ee5d`, 19.11.2026 — «К-13: гейт обозначений по пулу листов». Значение HEAD в документах не храним, источник — `git log -1` |
| Тесты | `venv\Scripts\python.exe -m pytest -q` → 892 passed, 0 падений, 216.90 с (прогон 19.11.2026) |
| Корпус | один тип ВС: Ми-8МТВ (метка `pages.aircraft_type` у всех листов), 49 документов, 13 700 листов |
| Граф | 15 111 узлов, 31 563 ребра, 23 листа без узлов (`reports/golden_run.json`, 18.11.2026) |
| Файл базы | `graph.db`, 507,1 МБ |

## 2. Метрики

Замер 19.11.2026 (`tests/golden/metrics.py` внутри полного прогона pytest, работа на копии `graph.db`, отчёт `reports/golden_run.json`). Золотой набор: 70 записей — 57 готовых (44 ожидают ответа, 11 ожидают отказа, 2 уточнение), 11 в `todo`, 2 `superseded` (e04 → t14, e05 → t11).

| Метрика | Значение | n | Требование |
|---|---|---|---|
| hit_at_5 | 0.7143 | 42 | ≥0.90 |
| hit_at_5_with_neighbors | 0.7857 | 42 | — |
| doc_hit_at_5 | 0.9524 | 42 | — |
| citation_precision | 1.000 (159/159) | 159 | ≥0.98 |
| refusal_on_miss | 0.000 | 12 | — |
| refusal_recall | 0.2727 | 11 | 0.80 |
| refusal_false_on_found | 0.000 | 30 | 0.00 |
| refusal_false | 0.000 (0 из 42; до К-13 — t14) | 42 | — |
| latency_median_ms | 1231.21 | 57 | — |

По категориям: explain — hit@5 0.750 (24), refusal_recall 0.250 (4); procedure — hit@5 0.6667 (15), refusal_recall 0.000 (5); fault — hit@5 0.6667 (3), refusal_recall 1.000 (2).

С замером 16.11.2026 (48 записей: hit@5 0.6774, precision 102/102) напрямую не сравнить: набор расширен до 70 записей (К-4г) и менялись каналы (К-2, К-3, К-6).

Полигоны: clarify-полигон, группа 1 — 4/10, группа 2 — 0/10, корпусные 28 answer (базовая линия `docs/HISTORY.md` §13 п.5); negative_recall полигона негативов — 0.50 (`docs/HISTORY.md` §13 п.3). Замер 14–16.11.2026, 18.11.2026 не перемерялся.

## 3. Флаги и значения по умолчанию (по коду)

| Переменная / константа | По умолчанию | Где |
|---|---|---|
| `PDFGRAPH_SEARCH_MODE` | `hybrid_gated` | `pdfgraph/query.py:64,67` |
| `ENABLED_GATES` | `numbers, designators, aircraft_type` | `pdfgraph/gates.py:105` |
| `PDFGRAPH_NORMS` | включён; выключают `0/false/off/no` | `pdfgraph/norms.py:37,41,155` |
| `NORMS_WEIGHT` | 2.0 — вес канала норм в RRF | `pdfgraph/norms.py:45` |
| `PDFGRAPH_TERMS` | включён; выключают `0/false/off/no` | `pdfgraph/terms.py:44,48,73` |
| `PDFGRAPH_NEIGHBORS` | включён; выключают `0/false` | `pdfgraph/answer.py:130,139` |
| `PDFGRAPH_RERANK` | выключен | `pdfgraph/rerank.py:63–66,107` |
| `PDFGRAPH_CROSSRERANK` | выключен, включают только `1/true/yes/on` | `pdfgraph/crossrerank.py:34,35,70` |
| `PDFGRAPH_CHUNK_CHANNEL` | выключен, включают только `1/true/yes/on` | `pdfgraph/query.py:810,811,824` |
| `PDFGRAPH_MIN_COSINE` | 0.18 (порог не отсекает — `docs/PITFALLS.md:42`) | `pdfgraph/embedding.py:47,453,465` |
| `PDFGRAPH_MODELS_DIR` | `C:\PDF_Data\models` | `pdfgraph/embedding.py:40,41,52` |
| `PDFGRAPH_OLLAMA_MODEL` | пусто — переформулировка вопроса выключена | `pdfgraph/rag_fusion.py:339` |
| `PDFGRAPH_WEB_PORT` | 8000 | `pdfgraph/web/__main__.py:29` |
| `PDFPREPARE_TESSERACT` | `pdfprepare\tesseract\` | `pdfprepare/bundle.py:25,32` |
| `HEADER_CHARS` | 400 — окно шапки при классификации листа | `pdfgraph/page_kind.py:78` |
| `PURPOSE_CHARS` | 800 — окно маркеров `purpose` (Д1в-1-А, было 400) | `pdfgraph/page_kind.py:85` |

Типы листа (`pdfgraph/page_kind.py:88–104`): содержательные `purpose, techcard, faults, contents, table, list, scheme, title, catalog`; служебные `blank, service, other`.

## 4. Что в работе

Документы порядка: бриф, регламент, глоссарий, шаблон карточки, §10 в `.clinerules` (18.11.2026); один факт — один файл, автономная работа, три попытки и эскалации (19.11.2026, карточка К-8).

Коммиты кода с 16.11 по 19.11.2026 (готово): К-2 — границы предложений, сокращения и нумерация; К-1 — сброс темы при новом вопросе, потерянная сессия, кнопка нового диалога; К-3 — проверка чисел и обозначений в пунктах показа; К-4г — золотой набор (`acceptable`, ловушки t01–t14, `superseded`); К-6 — вес канала норм при одновременном включении алиасов (`pdfgraph/rag_fusion.py`); К-13 — гейт обозначений по пулу листов (`pdfgraph/gates.py`, `pdfgraph/answer.py`).

Остаток Д1в — листы назначения 138, 150, 156: в Д1а они размечены `other`/`techcard` (`docs/HISTORY.md` §14 п.3, §15 п.6).

Дальше по плану — фаза Ф1 «доверие к ответу»: refusal_recall 0.2727 → 0.80, hit@5 0.7143 → 0.90 (`docs/PLANNER_BRIEF.md`).

## 5. Следующие задачи

Очередь и критерии — `docs/ROADMAP.md` §4 (единственный список), здесь не дублируется. Ближайшая карточка — К-14 (holdout и расширение золотого набора, тип «данные»); К-9 (эксперимент со стеммингом) остаётся открытой, решение по ней не принято; старые задачи (Д1в, ранжирование норм, число вопроса, модель-верификатор) стоят ниже в той же таблице.

## 6. Известные расхождения

- Clarify-полигон: §11.3 («фонарные 10/10») и §12.5 («clarify только е06») в `docs/HISTORY.md` описывают конфигурацию до веса Ф1.5.0; действующая базовая линия — §13.5 (группа 1 — 4/10, группа 2 — 0/10, корпусные 28 answer), старые значения помечены датой и причиной, не переписаны.
- §11.2 `docs/HISTORY.md` (clarify только гейт-путь, слотless не уточняются) снят §14.3: уточнение для «неполного» вопроса разрешено (`.clinerules`, раздел «Политика ответа»).
