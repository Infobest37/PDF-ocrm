"""К55: формула назначения «Для измерения … установлена …» (дефект Д7).

Контракты (писались ДО правки — ожидался RED):

- тир-2 детектора назначения (`pdfgraph/humanize._PURPOSE_TIER2_RE`)
  распознаёт существительное «измерение/измерения»: оборот РТЭ
  «Для измерения … установлена аппаратура X» — формула назначения;
- спаривание с объектом вопроса сохранено: без объекта на листе связка
  не считается назначением (чужой объект → purpose_found False);
- `explain_display` на таком листе не ставит пометку «не нашёл» и
  показывает предложение формулы, а не состав комплекта.

Живой замер «до» — карточка К54, дефект Д7 (лист РТЭ кн. 4 лист 242).
"""

from types import SimpleNamespace


class _FakeStore:
    """store.page_text без БД: один текст на любой лист."""

    def __init__(self, text: str):
        self._text = text

    def page_text(self, document: str, page: int) -> str:
        return self._text


#: Текст по мотивам РТЭ Ми-8МТВ-1 кн. 4, лист 242 (077.20.00, стр. 1/2):
#: формула назначения «Для измерения … установлена … 2ИА-6» + состав
#: комплекта перечнем (не назначение).
TEXT_2IA6 = "\n".join([
    "КОНТРОЛЬ ТЕМПЕРАТУРЫ - ОПИСАНИЕ И РАБОТА",
    "1. Общие сведения",
    "Для измерения температуры газов перед турбиной компрессора",
    "двигателей ТВ3-117ВМ на вертолете установлена сдвоенная",
    "измерительная аппаратура 2ИА-6, получающая сиг- нал от",
    "параллельно соединенных хромель-алюмелевых термопар типа Т-102.",
    "Принцип действия аппаратуры основан на компенсационном методе",
    "измерения термоэлектродвижущей силы термопары.",
    "В комплект аппаратуры 2ИА-6 входят:",
    "-сдвоенный указатель температуры 2УТ-6К;",
    "-сдвоенный усилитель 2УЭ-6Б;",
])

Q_2IA6 = "Зачем нужен 2ИА6"


def _fake_answer(question: str) -> SimpleNamespace:
    return SimpleNamespace(
        refusal=False,
        question=question,
        fragments=[SimpleNamespace(document="РТЭ кн. 4.pdf", page=242)],
        claims=[SimpleNamespace(text=TEXT_2IA6, evidence=[0],
                                answer_text=None)],
        neighbors=[],
    )


def test_k55_measurement_formula_is_purpose():
    """«Для измерения … установлена … 2ИА-6» — связка назначения."""
    from pdfgraph.humanize import explain_display_items

    items, purpose_found = explain_display_items(
        _FakeStore(TEXT_2IA6), Q_2IA6, "РТЭ кн. 4.pdf", 242)
    assert purpose_found, "формула «Для измерения … установлена» не найдена"
    joined = " ".join(items)
    assert "Для измерения температуры газов" in joined
    assert "2ИА-6" in joined
    # Состав комплекта («входят:») не выдаётся за назначение.
    assert "входят" not in joined.lower()


def test_k55_pairing_intact_foreign_object():
    """Без объекта вопроса на листе связка назначением не считается."""
    from pdfgraph.humanize import explain_display_items

    _items, purpose_found = explain_display_items(
        _FakeStore(TEXT_2IA6), "для чего нужен БВК-777", "РТЭ кн. 4.pdf", 242)
    assert not purpose_found, "чужой объект: назначение не подтверждено"


def test_k55_explain_display_no_fallback_note():
    """Пометка «не нашёл» не ставится, показ — предложение формулы."""
    from pdfgraph.humanize import explain_display

    display = explain_display(_FakeStore(TEXT_2IA6), _fake_answer(Q_2IA6))
    assert display is not None
    assert display["note"] == "", "пометка «не нашёл» на листе с формулой"
    joined = " ".join(display["items"])
    assert "Для измерения температуры газов" in joined
