"""К-38: слово нормы в вопросе — тоже вопрос о значении.

Живой вопрос владельца 25.11.2026: «Момент затяжки лап редуктора ВР-14».
Лидер выдачи — правильный лист (кн. 4 л.424, 10 фрагментов), но ответ
начинался с нормы болтов подкосов: «Момент затяжки болтов (90±8) кгс•м
[(900±80) Н•м]», а норма лап («Гайки затягиваются моментом 9...10 кгс•м
(90...100 Н•м)») стояла ниже.

Причина: вопрос без маркера значения («какой», «сколько», «?»). Слово
нормы «момент затяжки» описывает предмет вопроса, а
:func:`pdfgraph.norms.is_value_question` такие вопросы не признаёт — и
правило «лидер — лист со значением» (Ф1.29) и строка нормы (К-37.1)
молчат (`is_value_question` → ``(False, '', [])``).

Правка (в своём модуле `pdfgraph/norms.py`): слово нормы с зависимым
словом («момент затяжки», «давление масла», «высота щёток») — маркер
значения. Формулировки в форме проверки прибора («тарированный ключ»,
«шкала имеет риски», «цена деления», «предел измерения») маркером не
считаются — это не вопрос о норме.
"""

from pdfgraph.norms import is_value_question
from pdfgraph.query import Fragment
from pdfgraph.store import Store
from pdfprepare.normalize import normalize_for_search

VASO = "РЭ.pdf"

#: Живой лист кн. 4 л.424 (п. 2.3 «Лапы») — две нормы момента на одном
#: листе: болтов подкосов и гаек лап. Переносы слов как на листе.
K371_PAGE_424 = (
    "2.2. Прицепные подкосы\n"
    "Прицепной подкос состоит из трубы, к которой сверху и снизу приварены "
    "вилки. Труба Т50Х3 и вилки изготовлены из стали 30ХГСА.\n"
    "Подкосы к лапам на редукторе и прицепные подкосы к основным крепятся "
    "болтами 5 с гайками. Момент затяжки болтов (90±8) кгс•м [(900±80) Н•м].\n"
    "Л а п ы Правая, левая и задняя лапы спаренные, передние две - одинарные.\n"
    "Лапы изготавли- ваются из стали 40ХНМА и термообрабатываются до "
    "HRC=31...37. Каждая лапа устанав- ливается на редуктор с помощью "
    "центрирующего цилиндра и крепится к шпилькам главно- го редуктора "
    "гайками 3336А-14, которые контрятся шплинтами.\n"
    "Гайки затягиваются момен- том 9...10 кгс•м (90...100 Н•м).\n"
    "В отверстия лап запрессовываются шарнирные подшипники ШМ-25Ю с натягом "
    "0,006...0,042 мм.")


def _make_store(tmp_path, docs: dict[str, dict[int, str]]) -> Store:
    """Мини-граф: документ и листы с заданным текстом (как в test_k34)."""
    store = Store(str(tmp_path / "graph.db"))
    for doc, pages in docs.items():
        node = store.add_node("document", doc, label=doc)
        for page, text in pages.items():
            sheet_id = store.add_node("sheet", f"{doc}:{page}",
                                      document=doc, page=page)
            store.add_edge(node, sheet_id, "documented_on",
                           document=doc, page=page)
            store.upsert_page(doc, page, "Ми-8МТВ", "034.10.00", "", text,
                              normalize_for_search(text))
    return store


def test_k38_norm_word_without_marker_is_value_question():
    """«Момент затяжки лап редуктора ВР-14» — вопрос о значении.

    Было: ``(False, '', [])`` — правило лидера и строка нормы не
    включались, ответ начинался с нормы болтов.
    """
    ok, parameter, objects = is_value_question(
        "Момент затяжки лап редуктора ВР-14")
    assert ok is True, (ok, parameter, objects)
    assert parameter == "момент", parameter
    # Объекты вопроса — первые два значимых слова: основа «затяжк» и узел.
    assert objects[0].startswith("затяжк"), objects
    assert "редуктор" in objects, objects


def test_k38_plain_noun_is_not_value_question():
    """Одно слово параметра без зависимого слова — не вопрос о значении.

    «Расскажи про гидросистему редуктора» — тема, а не просьба назвать
    число: правила лидера и строки нормы не включаются.
    """
    ok, _parameter, _objects = is_value_question(
        "расскажи про гидросистему редуктора ВР-14")
    assert ok is False, ok


def test_k38_measuring_tool_question_is_not_value_question():
    """Формулировки про прибор — не вопрос о норме (ловушки набора К-37).

    «Тарированный ключ», «шкала имеет риски», «цена деления», «предел
    измерения» — описание прибора, а не норма затяжки. Слово нормы
    («момент затяжки») прибор в вопросе не перевешивает: затягивают
    тарированным ключом, а момент спрашивают отдельно.
    """
    for question in ("какой тарированный ключ применяется для затяжки",
                     "цена деления манометра гидросистемы",
                     "какой предел измерения у ключа момента",
                     "момент затяжки тарированным ключом при проверке"):
        ok, _parameter, _objects = is_value_question(question)
        assert ok is False, question


def test_k38_feet_norm_leads_without_marker(tmp_path):
    """Живой вопрос без маркера: строка нормы — гайки лап, не болты.

    Было: `norm_header_hint` пустая, ответ начинался с «Момент затяжки
    болтов (90±8) кгс•м».
    """
    from pdfgraph.answer import norm_header_hint

    store = _make_store(tmp_path, {VASO: {424: K371_PAGE_424}})
    fragments = [Fragment(document=VASO, page=424, system_code="034.10.00",
                          subsystem_code="", snippet="…обрезанный сниппет…",
                          char_start=0, char_end=10, score=1.0, kind="sheet")]
    hint = norm_header_hint(store, "Момент затяжки лап редуктора ВР-14",
                            fragments)
    assert "9...10 кгс•м" in hint, hint
    assert "болтов" not in hint, hint


def test_k38_bolts_question_keeps_bolts_norm(tmp_path):
    """Регресс: вопрос про болты подкосов — строка болтов, не гаек лап."""
    from pdfgraph.answer import norm_header_hint

    store = _make_store(tmp_path, {VASO: {424: K371_PAGE_424}})
    fragments = [Fragment(document=VASO, page=424, system_code="034.10.00",
                          subsystem_code="", snippet="…обрезанный сниппет…",
                          char_start=0, char_end=10, score=1.0, kind="sheet")]
    hint = norm_header_hint(store, "момент затяжки болтов подкосов",
                            fragments)
    assert "болтов" in hint, hint
