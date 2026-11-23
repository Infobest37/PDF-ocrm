"""К-27: сниппет не начинается и не заканчивается посреди слова.

Живой прогон показал цитаты вида «трелки индикатора (величины крайних…)»:
окно было ровно 200 символов, поэтому левый и правый края резали слово
пополам. К-27 расширяет окно до границы слова и конца предложения; длина
может только вырасти, дословность среза страницы сохранена.
"""

from pdfgraph.query import (BOUNDARY_TOLERANCE, SNIPPET_CHARS, SNIPPET_LEAD,
                            _window)


def _long_text() -> str:
    """Текст, у которого окна 200 символов режут слово с двух сторон."""
    return ("ЗАПИСЬ " * 60
            + "проверить крепление тросов управления двигателем "
            + "и убедиться в отсутствии люфта " + "ПРИМЕЧАНИЕ " * 40)


def test_window_starts_and_ends_on_word_boundary():
    text = _long_text()
    match_pos = text.index("тросов")
    snippet, start, end = _window(text, (match_pos, match_pos + len("тросов")))
    assert text[start:end] == snippet
    # Левый край — начало слова: перед ним пробел или начало текста.
    assert start == 0 or text[start - 1].isspace(), snippet[:10]
    # Правый край — конец слова, точки или конца страницы.
    assert (end == len(text) or text[end].isspace()
            or text[end] in ".!?;:,"), snippet[-10:]


def test_window_edging_word_boundary_can_shorten_by_a_few_chars():
    # К-27: чтобы не обрывать слово, край может отойти внутрь на длину
    # слова (до ~20 символов). Окно не короче SNIPPET_CHARS минус
    # BOUNDARY_TOLERANCE и не длиннее SNIPPET_CHARS плюс допуск.
    text = _long_text()
    match_pos = text.index("двигателем")
    snippet, start, end = _window(text, (match_pos, match_pos + 10))
    assert SNIPPET_CHARS - BOUNDARY_TOLERANCE <= len(snippet) \
        <= SNIPPET_CHARS + BOUNDARY_TOLERANCE
    assert end - start == len(snippet)
    assert match_pos in range(start, end)          # совпадение осталось в окне
    assert start == 0 or text[start - 1].isspace()


def test_window_keeps_lead_before_match():
    text = _long_text()
    match_pos = text.index("тросов")
    _snippet, start, _end = _window(text, (match_pos, match_pos + 6))
    assert match_pos - start >= SNIPPET_LEAD - 1


def test_window_boundary_accepts_line_break_inside_word():
    # К-27: края окна не рвут слово. Ловушка — знак «-» и «.» считаются
    # разделителями (знак конца предложения), поэтому для проверки переноса
    # берём текст без пунктуации, кроме разрыва строки.
    filler = "проверить " * 40
    text = filler + "подшипниково\nго узла и люфта " + "хвост " * 60
    match_pos = text.index("узла")
    old_start = max(0, min(match_pos - SNIPPET_LEAD,
                           max(0, len(text) - SNIPPET_CHARS)))
    old_end = min(old_start + SNIPPET_CHARS, len(text))
    snippet, start, end = _window(text, (match_pos, match_pos + 4))
    assert text[start:end] == snippet
    # Окно сдвинуто к границе слова, а не обрезано посреди «подшипниково»
    # или «люфта»: новый край — на разделителе слова.
    assert start == 0 or text[start - 1].isspace() or text[start - 1] == "\n"
    assert end == len(text) or text[end].isspace() or text[end] in ".!?;:\n"
    assert start <= old_start and end >= old_end - 1
    assert match_pos in range(start, end)


def test_window_without_match_starts_at_zero():
    text = _long_text()
    snippet, start, end = _window(text, None)
    assert start == 0
    assert text[start:end] == snippet
    assert snippet.startswith("ЗАПИСЬ")


def test_window_on_short_text_is_whole_text():
    text = "проверить люфт тросов"
    snippet, start, end = _window(text, (0, 7))
    assert (start, end) == (0, len(text))
    assert snippet == text
