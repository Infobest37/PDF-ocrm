def test_correct_answer_verifies(fx_store):
    from pdfgraph.answer import build_answer
    from pdfgraph.verify import verify_citations, all_verified
    a = build_answer(fx_store, "радиомаяк ПАРМ-406А")
    assert all_verified(verify_citations(a, fx_store)) is True

def test_tampered_claim_is_rejected(fx_store):
    from pdfgraph.answer import build_answer
    from pdfgraph.verify import verify_citations, all_verified
    a = build_answer(fx_store, "радиомаяк ПАРМ-406А")
    a.claims[0].text = "ПАРМ-406А устанавливается на хвостовой балке"
    checks = verify_citations(a, fx_store)
    assert all_verified(checks) is False
    assert any(c.reason == "текст не найден на листе" for c in checks)

# --- К-3: числовая честность показа -----------------------------------------


def _display(items, quote, note=""):
    """Словарь показа в форме humanize (лишние ключи не нужны проверке)."""
    return {"items": list(items), "quote": quote, "note": note,
            "source": "", "source_url": "", "page_mark": ""}


def test_display_elements_extracts_numbers_units_designations():
    """К-3: числа, единицы и обозначения извлекаются, номера пунктов — нет."""
    from pdfgraph.verify import display_elements

    text = ("Давление масла (3,5±0,5) кгс/см² не более 4,8; расход 0,3 л/ч; "
            "температура +150 °C; блок БСПИ-4-2 сер. 2; код 065.60.00; "
            "п. 2.3.16.")
    elements = display_elements(text)
    for expected in ("3,5", "0,5", "4,8", "0,3", "150", "кгс/см²", "л/ч",
                     "°C", "БСПИ-4-2", "065.60.00"):
        assert expected in elements, expected
    assert not any(element.startswith("2.3") for element in elements), elements


def test_display_item_with_tampered_number_removed():
    """К-3: в пункте «4,9», в цитате «4,8» — пункт не показывается."""
    from pdfgraph.answer import Claim
    from pdfgraph.verify import verify_display

    quote = "Давление масла при прогреве не более 4,8 кгс/см2."
    display = _display(
        ["Давление масла при прогреве не более 4,9 кгс/см2."], quote)
    filtered, checks = verify_display("", display, [Claim(quote, [0])])
    assert filtered is None, "единственный пункт снят — показ падает на сниппет"
    assert checks and checks[0].removed
    assert "4,9" in checks[0].reason


def test_display_item_with_tampered_designation_removed():
    """К-3: подмена обозначения («БСПИ-4-3» вместо «БСПИ-4-2») — пункт снят."""
    from pdfgraph.answer import Claim
    from pdfgraph.verify import verify_display

    quote = "Блок БСПИ-4-2 предназначен для сбора полетной информации."
    display = _display(
        ["Блок БСПИ-4-3 предназначен для сбора полетной информации."],
        quote)
    filtered, checks = verify_display("", display, [Claim(quote, [0])])
    assert filtered is None
    assert checks[0].removed
    assert "БСПИ-4-3" in checks[0].reason


def test_display_keeps_grounded_items():
    """К-3: честные пункты остаются, причин нет."""
    from pdfgraph.answer import Claim
    from pdfgraph.verify import verify_display

    quote = ("Давление масла (3,5+0,5) кгс/см? при температуре масла "
             "не более 150 °С.")
    display = _display([
        "Давление масла (3,5±0,5) кгс/см² на режиме выше малого газа.",
        "Температура масла не более 150 °C.",
    ], quote)
    filtered, checks = verify_display("", display, [Claim(quote, [0])])
    assert filtered is not None
    assert filtered["items"] == display["items"]
    assert checks == []


def test_display_unit_ocr_variants_are_equal():
    """К-3: «кгс/см²», «кгс/см2», «кго/см?» — один и тот же элемент."""
    from pdfgraph.answer import Claim
    from pdfgraph.verify import verify_display

    quote = "Давление масла не менее 2 кго/см?"
    display = _display(["Давление масла не менее 2 кгс/см²."], quote)
    filtered, checks = verify_display("", display, [Claim(quote, [0])])
    assert filtered is not None and filtered["items"], checks
    assert checks == []


def test_display_sheet_text_pool_keeps_page_numbers():
    """К-3: число вне 220-символьной цитаты, но дословно на листе, — остаётся."""
    from pdfgraph.answer import Claim
    from pdfgraph.verify import verify_display

    quote = "Давление масла на режиме малого газа не менее 2 кгс/см?."
    page_text = (quote + " Давление масла при прогреве не более "
                  "4,8 кгс/см?.")
    display = _display(
        ["Давление масла при прогреве не более 4,8 кгс/см²."], quote)
    filtered, checks = verify_display("", display, [Claim(quote, [0])],
                                      page_text)
    assert filtered is not None and filtered["items"]
    assert checks == []


def test_display_skips_section_and_page_numbers():
    """К-3: номера пунктов («2.3.16.») не сверяются с доказательством."""
    from pdfgraph.answer import Claim
    from pdfgraph.verify import verify_display

    quote = "Давление масла (3,5+0,5) кгс/см2."
    display = _display(["2.3.16. Давление масла (3,5+0,5) кгс/см2."], quote)
    filtered, checks = verify_display("", display, [Claim(quote, [0])])
    assert filtered is not None and filtered["items"]
    assert checks == []


def test_answer_text_with_invented_number_is_reported():
    """К-3: число в человеческом абзаце вне доказательства — причина в отчёт."""
    from pdfgraph.answer import Claim
    from pdfgraph.verify import verify_display

    quote = "Давление масла при прогреве не более 4,8 кгс/см2."
    display = _display(
        ["Давление масла при прогреве не более 4,8 кгс/см2."], quote)
    filtered, checks = verify_display(
        "При прогреве допускается давление не более 5,2 кгс/см².",
        display, [Claim(quote, [0])])
    assert filtered is not None and filtered["items"]
    assert len(checks) == 1 and not checks[0].removed
    assert "5,2" in checks[0].reason


def test_missing_sheet_is_rejected(fx_store):
    from pdfgraph.answer import Answer, Claim
    from pdfgraph.query import Fragment
    from pdfgraph.verify import verify_citations
    a = Answer(question="q", claims=[Claim("есть", [0])],
               fragments=[Fragment("нет-такого.pdf", 999, "", "", "есть", 0, 4, 1.0, "text")])
    checks = verify_citations(a, fx_store)
    assert checks[0].ok is False and checks[0].reason == "лист отсутствует в графе"
