"""К-49: норм-канал не запирает верную выдачу, когда слово параметра —
имя узла («расход» в «расходный бак»).

Что проверяется:
- «расходный» — предмет блока, а не норма расхода: на листе, который
  упоминает бак, числа «литр в минуту/час» нет, и канал норм обязан
  молчать (до правки — отказ «нормы не нашёл» на верной выдаче);
- числовой вопрос без числа на листах по-прежнему получает отказ: правка
  не ослабляет проверку нормы (ловушки не «зеленеют»);
- узел вне замкнутого списка («входит») на листе не требуется: достаточно
  предмета, который лист знает;
- цитата вернувшегося ответа дословна и проходит `verify_citations`.

Поиск, индекс, `pages.text` и проверка цитат не меняются — правка живёт
в конце `param_norm_verdict` (pdfgraph/answer.py).
"""

from pdfgraph.answer import build_answer, param_norm_verdict
from pdfgraph.query import Fragment
from pdfgraph.store import Store
from pdfgraph.verify import verify_citations
from pdfprepare.normalize import normalize_for_search

DOC_RTE = "Руководство по технической эксплуатации РТЭ Ми-8МТВ-1 кн. 3.pdf"
AIRCRAFT = "Ми-8МТВ"

#: Лист о расходном баке: слово «расходный» есть, числа расхода нет.
TEXT_BAK = ("Топливная система. Бак топливный расходный. Вместимость\n"
            "топливных баков в литрах: расходного непротектированного 445\n"
            "+/- 10. Заправьте расходный бак.")
#: Лист о другом: «расход» в смысле нормы, но с единицей литр/час.
TEXT_RASHOD = "2.3.15. Расход масла двигателя не более 0,3 л/ч"
#: Лист без узла вопроса и без нормы (карточка дефекта).
TEXT_DEFEKT = "Низкое давление масла в двигателе. Проверьте датчик."
#: Параметрический лист: «давление» есть, единицы класса нет.
TEXT_DAVLENIE = "давление масла контролируется по манометру"


def _make_store(tmp_path, pages: dict[int, str], document: str) -> Store:
    """Мини-граф: один документ с заданными листами."""
    store = Store(str(tmp_path / "graph.db"))
    doc = store.add_node("document", document, label=document)
    for page, text in pages.items():
        sheet = store.add_node("sheet", f"{document}:{page}", document=document,
                               page=page)
        store.add_edge(doc, sheet, "documented_on", document=document,
                       page=page)
        store.upsert_page(document, page, AIRCRAFT, "012.20.00", "", text,
                          normalize_for_search(text))
    return store


def _fragment(page: int, document: str = DOC_RTE) -> Fragment:
    """Фрагмент выдачи по листу document:page (сниппет обрезан, как в жизни)."""
    return Fragment(document=document, page=page, system_code="012.20.00",
                    subsystem_code="", snippet="…обрезанный сниппет…",
                    char_start=0, char_end=10, score=1.0, kind="sheet")


# --- основной дефект: верная выдача, а канал норм отказывает ----------------

def test_spendable_tank_question_is_not_norm_question(tmp_path):
    """«Что входит в расходный бак?» — гейт молчит: «расходный» имя бака."""
    store = _make_store(tmp_path, {244: TEXT_BAK}, DOC_RTE)
    try:
        assert param_norm_verdict(
            store, "Что входит в расходный бак?", [_fragment(244)]) == ""
    finally:
        store.close()


def test_spendable_tank_answer_is_given_not_refused(tmp_path):
    """Ответ выдаётся: отказ был ложным (до правки refusal=True)."""
    store = _make_store(tmp_path, {244: TEXT_BAK}, DOC_RTE)
    try:
        answer = build_answer(store, "Что входит в расходный бак?")
        assert answer.refusal is False
        assert answer.claims
        assert answer.param_norm_missing == ""
        assert answer.fragments[0].page == 244
    finally:
        store.close()


def test_spendable_tank_quote_is_verbatim(tmp_path):
    """Цитата вернувшегося ответа дословна и подтверждена проверкой."""
    store = _make_store(tmp_path, {244: TEXT_BAK}, DOC_RTE)
    try:
        answer = build_answer(store, "Что входит в расходный бак?")
        quote = answer.claims[0].text
        page_text = store.page_text(DOC_RTE, 244)
        assert quote in page_text, "цитата не дословна"
        assert all(check.ok for check in verify_citations(answer, store))
    finally:
        store.close()


def test_node_word_need_not_be_on_page(tmp_path):
    """«входит» на листе не требуется: лист знает предмет «расходн»."""
    store = _make_store(tmp_path, {244: TEXT_BAK}, DOC_RTE)
    try:
        assert "входит" not in TEXT_BAK.lower()
        assert param_norm_verdict(
            store, "Что входит в расходный бак?", [_fragment(244)]) == ""
    finally:
        store.close()


# --- правка не ослабляет проверку нормы -------------------------------------

def test_numeric_question_without_number_still_refused(tmp_path):
    """Числовой вопрос: числа нет и предмета вопроса на листах нет — отказ."""
    store = _make_store(tmp_path, {40: TEXT_DAVLENIE}, DOC_RTE)
    try:
        status = param_norm_verdict(
            store, "какое давление масла в двигателе ТВ3-117",
            [_fragment(40)])
        assert "нормы не нашёл" in status
        refused = build_answer(
            store, "какое давление масла в двигателе ТВ3-117")
        assert refused.refusal is True
    finally:
        store.close()


def test_number_with_unit_is_still_normal_answer(tmp_path):
    """Норма с единицей на листе — обычный ответ, правило не мешает."""
    store = _make_store(tmp_path, {40: TEXT_RASHOD}, DOC_RTE)
    try:
        assert param_norm_verdict(
            store, "каков максимальный расход масла двигателя",
            [_fragment(40)]) == ""
    finally:
        store.close()


def test_procedure_and_defect_questions_still_silent(tmp_path):
    """Процедура и запись дефекта — канал норм молчит, как и до правки."""
    store = _make_store(tmp_path, {40: TEXT_DEFEKT}, DOC_RTE)
    try:
        assert param_norm_verdict(
            store, "как проверить давление масла в двигателе?",
            [_fragment(40)]) == ""
        assert param_norm_verdict(
            store, "почему не держит давление масла?",
            [_fragment(40)]) == ""
    finally:
        store.close()


def test_deeper_page_still_finds_norm(tmp_path):
    """Норма глубже топ-3 по-прежнему находится — отказ не выдаётся."""
    pages = {40: TEXT_DEFEKT, 41: TEXT_DEFEKT, 42: TEXT_DEFEKT,
             43: TEXT_RASHOD}
    store = _make_store(tmp_path, pages, DOC_RTE)
    fragments = [_fragment(page) for page in pages]
    try:
        assert param_norm_verdict(
            store, "каков максимальный расход масла двигателя",
            fragments) == ""
    finally:
        store.close()
