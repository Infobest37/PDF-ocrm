# -*- coding: utf-8 -*-
"""К-13: гейт обозначений смотрит пул, а не только лидера.

Контракты карточки (``docs/cards/К13-гейт-обозначений-по-пулу.md``):

- лидер провалил включённый гейт, а лист пула проходит все включённые
  гейты — ответ даётся этим листом, он же лидер ответа;
- кандидат берётся только из документа лидера; если лидер — дополнение
  (``documents.layer = supplement``), допустима базовая книга
  (``layer = base``): дополнение лишь дополняет её, раздел живёт в
  базовой книге;
- лист чужого дополнения не поднимается;
- лист, который сам проваливает включённый гейт, не поднимается;
- пул без кандидата — прежнее уточнение, поиск и пороги не меняются.

Тесты написаны до реализации: без :func:`pdfgraph.gates.pool_leader`
они падают на импорте.
"""

from __future__ import annotations

from pdfgraph.documents import fill_missing
from pdfgraph.query import Fragment
from pdfgraph.store import Store
from pdfprepare.normalize import normalize_for_search

DOC = "Редуктор ВР-14_7871 РЭ (изм. 17 от 10.09.2021).pdf"
OTHER_DOC = "Каталог деталей Ми-8МТВ-1 кн. 2.pdf"
SUPP_LEADER = "Доп. к РТЭ Д-1697 кн.2 для вертолета 22217 22562.pdf"
SUPP_OTHER = "Доп. к РТЭ Д-1697 кн.1 для вертолета 22810.pdf"
BASE_BOOK = ("Руководство по технической эксплуатации РТЭ Ми-8МТВ-1 "
             "кн. 2 (изм. от 13.12.2024).pdf")
AIR = "Ми-8МТВ"
CODE = "084.00.00"

QUESTION = ("какое давление масла допускается в редукторе ВР-14 "
            "при температуре +35")
#: Лидер: ни обозначения, ни числа вопроса на листе нет.
TEXT_LEADER = "Давление масла в редукторе проверяют на режиме висения."
#: Кандидат пула: и обозначение, и число вопроса на листе.
TEXT_GOOD = ("Давление масла в редукторе ВР-14 при температуре +35 °C — "
             "не менее 0,5 кгс/см2.")
#: Пустой лист пула: конкретики вопроса нет.
TEXT_PLAIN = "Общие сведения о редукторе и его обслуживании."


def _store(tmp_path, rows: list[tuple[str, int, str]]) -> Store:
    """Store с листами ``(документ, лист, текст)``; слой — по имени файла."""
    store = Store(str(tmp_path / "graph.db"))
    for document, page, text in rows:
        store.upsert_page(document, page, AIR, CODE, "", text,
                          normalize_for_search(text))
    fill_missing(store)
    return store


def _fragment(store: Store, document: str, page: int,
              score: float = 0.9) -> Fragment:
    """Фрагмент выдачи по листу базы; текст — дословный из ``pages``."""
    text = store.page_text(document, page)
    return Fragment(
        document=document, page=page, system_code=CODE, subsystem_code="",
        snippet=text, char_start=0, char_end=len(text), score=score,
        kind="",
    )



def test_pool_leader_raises_same_document_sheet(tmp_path):
    """Лидер без обозначения, лист того же документа с ним — ответ."""
    from pdfgraph.gates import decide_outcome

    store = _store(tmp_path, [(DOC, 10, TEXT_LEADER), (DOC, 20, TEXT_GOOD)])
    try:
        fragments = [_fragment(store, DOC, 10), _fragment(store, DOC, 20)]
        outcome = decide_outcome(store, QUESTION, fragments)
        assert outcome.decision == "answer"
        assert outcome.fragments[0].page == 20
        assert outcome.fragments[0].document == DOC
    finally:
        store.close()


def test_pool_leader_skips_foreign_document(tmp_path):
    """Кандидат в чужом документе (лидер — базовая книга) не поднимается."""
    from pdfgraph.gates import decide_outcome

    store = _store(tmp_path, [(DOC, 10, TEXT_LEADER),
                              (OTHER_DOC, 5, TEXT_GOOD)])
    try:
        fragments = [_fragment(store, DOC, 10), _fragment(store, OTHER_DOC, 5)]
        outcome = decide_outcome(store, QUESTION, fragments)
        assert outcome.decision == "clarify"
    finally:
        store.close()


def test_pool_leader_prefers_base_book_for_supplement_leader(tmp_path):
    """Лидер — дополнение: поднимается базовая книга, не чужое дополнение."""
    from pdfgraph.gates import decide_outcome

    store = _store(tmp_path, [
        (SUPP_LEADER, 10, TEXT_LEADER),
        (SUPP_OTHER, 7, TEXT_GOOD),
        (BASE_BOOK, 30, TEXT_GOOD),
    ])
    try:
        fragments = [
            _fragment(store, SUPP_LEADER, 10),
            _fragment(store, SUPP_OTHER, 7),
            _fragment(store, BASE_BOOK, 30),
        ]
        outcome = decide_outcome(store, QUESTION, fragments)
        assert outcome.decision == "answer"
        assert outcome.fragments[0].document == BASE_BOOK
        assert outcome.fragments[0].page == 30
    finally:
        store.close()


def test_pool_without_candidate_keeps_clarify(tmp_path):
    """Ни один лист пула не проходит гейт — прежнее уточнение."""
    from pdfgraph.gates import decide_outcome

    # Обозначение в корпусе есть (третий документ), но ни на одном листе
    # пула — отказа «обозначения нет в документации» не возникает.
    store = _store(tmp_path, [(DOC, 10, TEXT_LEADER),
                              (OTHER_DOC, 5, TEXT_PLAIN),
                              ("РЭ Ми-8МТВ-1 кн. 3.pdf", 3, TEXT_GOOD)])
    try:
        fragments = [_fragment(store, DOC, 10), _fragment(store, OTHER_DOC, 5)]
        outcome = decide_outcome(store, QUESTION, fragments)
        assert outcome.decision == "clarify"
    finally:
        store.close()


def test_build_answer_quotes_promoted_sheet(tmp_path, monkeypatch):
    """Ответ и цитата — с поднятого листа пула, дословно."""
    import pdfgraph.answer as answer_module
    from pdfgraph.answer import build_answer
    from pdfgraph.verify import all_verified, verify_citations

    store = _store(tmp_path, [(DOC, 10, TEXT_LEADER), (DOC, 20, TEXT_GOOD)])
    try:
        fragments = [_fragment(store, DOC, 10), _fragment(store, DOC, 20)]
        monkeypatch.setattr(answer_module, "search",
                            lambda *_args, **_kwargs: fragments)

        answer = build_answer(store, QUESTION, search_mode="lexical")

        assert answer.refusal is False
        assert answer.clarification is None
        assert answer.fragments[0].page == 20
        assert answer.claims
        assert answer.claims[0].evidence[0] == 0
        assert all_verified(verify_citations(answer, store))
    finally:
        store.close()
