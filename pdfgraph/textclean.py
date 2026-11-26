"""Ф1.11: чистка поискового текста — заполнители строк и OCR-мусор.

Функция :func:`clean_search_text` принимает ДОСЛОВНЫЙ текст листа
(``pages.text``) и возвращает очищенную копию, из которой затем строится
поисковый индекс (``pages_fts.body`` через ``normalize_for_search``).
Сам ``pages.text`` никогда не перезаписывается: verify обязан
подтверждать цитаты символ в символ по исходному тексту.

Правила (карточка Ф1.11, уточнение владельца):
1. точечные заполнители: последовательности из 4+ точек вырезаются;
2. OCR-«гребёнка»: пробег из 8+ символов, все буквы которого — строчные
   из набора {н, е, м, и, ы}, вырезается целиком (ограничения на число
   уникальных букв нет; реальные слова из этих букв короче восьми —
   «менее» 5, «мнение»/«имение» 6);
3. единицы: «кгс/см?», «кгс/см2», «кго/см?», «кг/см?» приводятся к
   «кгс/см2»; «°С»/«°C» (кириллица/латиница) — к одной форме «°C»;
4. склейки: стык строчной и прописной кириллицы внутри токена
   («ДавлениеМасла») разбивается пробелом по границе регистра.

Правило чистит копию для индекса и никогда не применяется к полям
документа, цитатам и проверке цитат.

Ф1.17: :func:`clean_search_text_mapped` возвращает дополнительно карту
позиций — на каждый символ очищенного текста диапазон ``(start, end)``
в ИСХОДНОМ тексте, из которого он получен. Карта позволяет резать чанки
и сниппеты по очищенному тексту, а срезы брать дословно из исходного —
``pages.text``, цитаты и verify не трогаются.
"""

import re

from pdfprepare.normalize import normalize_for_search

#: OCR-«гребёнка»: 8+ строчных букв из набора {н, е, м, и, ы}.
_COMB_RE = re.compile(r"[неимы]{8,}")
#: Точечные заполнители строк: 4+ точки подряд.
_DOTS_RE = re.compile(r"\.{4,}")
#: Стык строчной и прописной кириллицы внутри токена.
_CASE_BOUNDARY_RE = re.compile(r"(?<=[а-яё])(?=[А-ЯЁ])")
#: Единицы давления с OCR-мусором → каноничная форма «кгс/см2»;
#: хвостовой символ (?/*/”/2) поглощается — замена идемпотентна.
_PRESSURE_UNIT_RE = re.compile(r"\bкг(?:с|о)?\s*/\s*см\s*[?*”\"2]",
                               re.IGNORECASE)
#: Варианты знака градуса Цельсия → одна форма.
_CELSIUS_RE = re.compile(r"°\s*[CС]", re.IGNORECASE)

# К-45: обозначение с гомоглифом «З» вместо цифры «3» («ИМ-ЗА» на л.268).
#: Слово целиком в верхнем регистре/цифрах/разделителях — слово «из-за»
#: отсекается, «ИМ-ЗА»/«ТВЗ-117» проходят.
_UPPER_TOKEN_RE = re.compile(r"^[А-ЯЁA-Z][А-ЯЁA-Z0-9/.,-]*$")
#: Буквенная основа цифрового токена: «им-3а» → «ИМ», «тв3-117» → «ТВ».
_BASE_RE = re.compile(r"^[А-ЯЁA-Z]+")
#: Цифровой токен тела индекса: есть хотя бы одна цифра.
_DIGIT_TOKEN_RE = re.compile(r"^\S*\d\S*$")
#: Кириллическая «З» — то, что заменяется на цифру «3».
_KIRILLIC_Z = "З"


def clean_search_text(text: str) -> str:
    """Очищенная копия текста для поискового индекса (Ф1.11).

    Аргумент — дословный текст листа; результат — только для индекса
    (``pages_fts.body``), исходные данные не меняются. Идемпотентно:
    повторная чистка результата даёт тот же результат. Делегирует в
    :func:`clean_search_text_mapped` — строка байт-в-байт та же.
    """
    cleaned, _spans = clean_search_text_mapped(text)
    return cleaned


#: Схлопывание пробельных последовательностей — последний проход чистки.
_WHITESPACE_RE = re.compile(r"\s+")


def _mapped_sub(pattern: re.Pattern, repl: str, text: str,
                spans: list[tuple[int, int]]) -> tuple[str,
                                                       list[tuple[int, int]]]:
    """``re.sub`` с ведением карты: cleaned[i] → (start, end) в исходнике.

    ``spans`` параллелен ``text`` и всегда ссылается на ИСХОДНЫЙ текст
    листа. Символы замены отображаются на весь диапазон совпадения
    (многие-к-одному — при чтении используются только границы).
    Нулевая ширина совпадения (стык регистра Ф1.11) даёт синтетический
    символ с пустым диапазоном в точке стыка исходника.
    """
    out: list[str] = []
    out_spans: list[tuple[int, int]] = []
    pos = 0
    for match in pattern.finditer(text):
        start, end = match.start(), match.end()
        if start > pos:
            out.append(text[pos:start])
            out_spans.extend(spans[pos:start])
        if start == end:  # нулевая ширина: точка между символами исходника
            out_spans.append((spans[start][0], spans[start][0])
                             if start < len(spans) else (len(text), len(text)))
        else:
            out_spans.extend((spans[start][0], spans[end - 1][1])
                             for _ in repl)
        out.append(repl)
        pos = end
    out.append(text[pos:])
    out_spans.extend(spans[pos:])
    return "".join(out), out_spans


def clean_search_text_mapped(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Очищенная копия текста и карта позиций в исходник (Ф1.17).

    Возвращает ``(cleaned, spans)``: ``spans[i]`` — диапазон ``(start, end)``
    в исходном тексте, породивший ``cleaned[i]``. Правила чистки — те же,
    что в :func:`clean_search_text` (Ф1.11), строка результата совпадает
    байт-в-байт. Срез ``text[spans[i][0]:spans[j][1]]`` — дословный фрагмент
    исходника, соответствующий ``cleaned[i:j + 1]``. Идемпотентно.
    """
    cleaned = text
    spans: list[tuple[int, int]] = [(i, i + 1) for i in range(len(text))]
    cleaned, spans = _mapped_sub(_PRESSURE_UNIT_RE, "кгс/см2", cleaned, spans)
    cleaned, spans = _mapped_sub(_CELSIUS_RE, "°C", cleaned, spans)
    cleaned, spans = _mapped_sub(_CASE_BOUNDARY_RE, " ", cleaned, spans)
    cleaned, spans = _mapped_sub(_COMB_RE, " ", cleaned, spans)
    cleaned, spans = _mapped_sub(_DOTS_RE, " ", cleaned, spans)
    cleaned, spans = _mapped_sub(_WHITESPACE_RE, " ", cleaned, spans)
    # Тот же .strip(), что в clean_search_text: края и их диапазоны срезаются.
    while cleaned.startswith(" "):
        cleaned = cleaned[1:]
        spans = spans[1:]
    while cleaned.endswith(" "):
        cleaned = cleaned[:-1]
        spans = spans[:-1]
    return cleaned, spans


# --- К-45: гомоглиф «З»/«3» в обозначении -----------------------------------


def designator_z_variants(text: str, digit_bases: set[str]) -> list[str]:
    """Цифровые варианты обозначений с гомоглифом «З» вместо «3» (К-45).

    ``text`` — текст листа до понижения регистра (регистр — опорный
    признак обозначения), ``digit_bases`` — буквенные основы цифровых
    токенов корпуса в ВЕРХНЕМ регистре («им-3а» → «ИМ»).

    Токен получает вариант «З→3», если: срезана хвостовая пунктуация,
    токен целиком прописными/цифрами/разделителями, в нём есть дефис и
    кириллическая «З», длина ≤ 8 без цифр или ≤ 12 с цифрами, и при
    этом либо в токене уже есть цифра, либо его основа встречается в
    ``digit_bases``. Возвращает варианты без повторов, в порядке первого
    появления. Никакие другие пары («О↔0», «Ч↔4») не порождаются: гейт
    обозначений их не приравнивает (gates.py:471).
    """
    variants: list[str] = []
    seen: set[str] = set()
    for raw in text.split():
        token = raw.strip(".,;:()")
        if not token or _KIRILLIC_Z not in token:
            continue
        if "-" not in token or not _UPPER_TOKEN_RE.match(token):
            continue
        has_digit = any(char.isdigit() for char in token)
        if len(token) > (12 if has_digit else 8):
            continue
        if not has_digit:
            base_match = _BASE_RE.match(token)
            base = base_match.group(0) if base_match else ""
            if not base or base not in digit_bases:
                continue
        variant = token.replace(_KIRILLIC_Z, "3")
        if variant != token and variant not in seen:
            seen.add(variant)
            variants.append(variant)
    return variants


def digit_bases_from_connection(connection) -> set[str]:
    """Буквенные основы цифровых токенов тела индекса (К-45).

    Читает ``pages_fts.body`` (индекс уже нормализован: нижний регистр)
    и возвращает основы в ВЕРХНЕМ регистре. Нужна при переиндексации:
    триггер «основа встречается в цифровом токене» требует знания
    корпуса.
    """
    bases: set[str] = set()
    for (body,) in connection.execute("SELECT body FROM pages_fts"):
        if not body:
            continue
        for token in body.split():
            if not _DIGIT_TOKEN_RE.match(token):
                continue
            base_match = _BASE_RE.match(token.upper())
            if base_match:
                bases.add(base_match.group(0))
    return bases


def search_body(text: str, digit_bases: set[str] | None = None) -> str:
    """Тело поискового индекса ``pages_fts.body`` (Ф1.11 + К-45).

    Основная часть — ``normalize_for_search(clean_search_text(text))``,
    как было до К-45. Затем к ней ДОПИСЫВАЮТСЯ цифровые варианты
    обозначений (:func:`designator_z_variants`), по одному на вхождение:
    частота варианта повторяет частоту токена, BM25 не искажается.
    Исходные токены остаются на месте — правило аддитивно, ни одно
    прежнее совпадение не исчезает. ``pages.text`` не меняется: цитаты
    и проверка цитат берутся только оттуда.
    """
    body = normalize_for_search(clean_search_text(text))
    if not digit_bases:
        return body
    variants = designator_z_variants(clean_search_text(text), digit_bases)
    if not variants:
        return body
    return f"{body} {normalize_for_search(' '.join(variants))}"
