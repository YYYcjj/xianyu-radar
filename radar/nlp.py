"""A small, offline Chinese requirement parser.

It is deliberately conservative and only an input helper: the UI lets the
user check and edit every field after parsing. No network or AI call is made.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any


_NUM = r"(?:\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万]+)"
_UNIT = r"万|[kK千]"
_RANGE_RE = re.compile(
    rf"(?P<a>{_NUM})\s*(?P<au>{_UNIT})?\s*(?:元|块)?\s*"
    rf"(?:-|~|～|—|–|到|至)\s*(?:[¥￥]\s*)?"
    rf"(?P<b>{_NUM})\s*(?P<bu>{_UNIT})?\s*(?:元|块)?"
)
_UPPER_PREFIX_RE = re.compile(
    rf"(?:预算|心理价位|心里价位|目标价|最高|最多|上限|封顶|不超过|不高于|"
    rf"不能超过|控制在|大约|大概|顶多)\s*"
    rf"(?:(?:是|在|为|给|给到|到|不超过|不高于|要)\s*)?"
    rf"(?:[¥￥]\s*)?(?P<n>{_NUM})\s*(?P<u>{_UNIT})?\s*(?:元|块)?"
    rf"\s*(?:以内|以下|内|左右|上下|封顶)?"
)
_UPPER_SUFFIX_RE = re.compile(
    rf"(?:[¥￥]\s*)?(?P<n>{_NUM})\s*(?P<u>{_UNIT})?\s*(?:元|块)?"
    rf"\s*(?:以内|以下|封顶|左右|上下)"
)
_LOWER_PREFIX_RE = re.compile(
    rf"(?:至少|最低|最低价|不低于|不少于|起价|高于|超过)\s*"
    rf"(?:(?:是|在|为|要|得)\s*)?(?:[¥￥]\s*)?"
    rf"(?P<n>{_NUM})\s*(?P<u>{_UNIT})?\s*(?:元|块)?"
)
_LOWER_SUFFIX_RE = re.compile(
    rf"(?:[¥￥]\s*)?(?P<n>{_NUM})\s*(?P<u>{_UNIT})?\s*(?:元|块)?"
    rf"\s*(?:以上|起步|往上)"
)
_CURRENCY_RE = re.compile(rf"[¥￥]\s*(?P<n>{_NUM})\s*(?P<u>{_UNIT})?")
_AMOUNT_RE = re.compile(rf"(?P<n>{_NUM})\s*(?P<u>{_UNIT})?\s*(?:元|块)")

_NEG_RE = re.compile(
    r"(?:不要|不想要|不能要|不接受|不考虑|排除|避开|拒绝|不碰|勿选|不需要|"
    r"不得有|不能有|别有|不是|并非|不要有|不准有)"
)
_ABSENCE_RE = re.compile(
    r"(?:无|没有|不带|不含)\s*(拆修|维修|暗病|进水|磕碰|划痕|瑕疵|拆机|翻新|"
    r"账号锁|id锁|锁)",
    re.IGNORECASE,
)
_POS_BOUNDARY_RE = re.compile(
    r"(?:但是|但|不过|只要|只收|只接受|最好|希望|尽量|优先|必须|一定要|必须要|"
    r"硬性要求|要求|需要|得要|得是|价格|预算|谢谢|谢了|麻烦了|拜托|就行|就好|"
    r"就可以了|[¥￥])"
)
_POS_AFTER_COMMA_RE = re.compile(
    r"[，,]\s*(?=(?:要|想|希望|最好|需要|必须|要求|能|可以|而且|并|还有|然后))"
)
_POS_MARKER_RE = re.compile(
    r"(?:必须|一定要|必须要|只要|只收|只接受|要求|硬性要求|得要|得是|必须是|只考虑|限定)"
    r"\s*(?:是|为|有|要|带|支持)?\s*([^，,。.;；!！?？\n]+)"
)
_SOFT_CONTEXT_RE = re.compile(
    r"(?:最好|希望|尽量|优先|如果能|要是能|可以|能接受|也可以|更佳|更好|就行|也行)"
)
_SOFT_FILLER_RE = re.compile(
    r"(?:最好能|最好有|最好|希望|尽量|优先考虑|优先|如果能|要是能|也可以|都行|"
    r"都可以|更好|更佳|就行|也行|能包邮|包邮更好)"
)

_KNOWN_INCLUDE = [
    "未拆封",
    "仅拆封",
    "几乎全新",
    "99新",
    "98新",
    "95新",
    "9成新",
    "全新",
    "国行",
    "港版",
    "美版",
    "日版",
    "在保",
    "验货宝",
    "个人闲置",
    "包邮",
]
# 说法不同但含义相同的条件，统一映射到可匹配的词。
_KNOWN_INCLUDE_ALIASES = {
    "有发票": "发票",
    "带发票": "发票",
    "提供发票": "发票",
    "能开发票": "发票",
}
_STOP_TERMS = {"谢谢", "谢了", "拜托", "麻烦了", "好吗", "就行", "就好", "也可以", "都行"}
_CITIES = [
    "北京",
    "上海",
    "广州",
    "深圳",
    "杭州",
    "苏州",
    "南京",
    "成都",
    "重庆",
    "武汉",
    "西安",
    "天津",
    "长沙",
    "郑州",
    "青岛",
    "厦门",
    "合肥",
    "福州",
    "济南",
    "昆明",
    "沈阳",
    "大连",
    "宁波",
    "无锡",
    "东莞",
    "佛山",
    "珠海",
    "海口",
    "太原",
    "石家庄",
    "南昌",
    "贵阳",
    "南宁",
    "兰州",
    "哈尔滨",
    "长春",
    "江浙沪",
]

_CN_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}


def _cn_to_number(text: str) -> float | None:
    text = text.strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    # 口语省略：三千五 -> 3500，两百五 -> 250，一万二 -> 12000
    colloquial = re.fullmatch(r"(.+[十百千万])([一二两三四五六七八九])", text)
    if colloquial:
        base = _cn_to_number(colloquial.group(1))
        last = _CN_DIGITS[colloquial.group(2)]
        previous_unit = {"万": 1000, "千": 100, "百": 10}.get(colloquial.group(1)[-1])
        if base is not None and previous_unit:
            return base + last * previous_unit
    total = 0
    section = 0
    number = 0
    seen = False
    for char in text:
        if char in _CN_DIGITS:
            number = _CN_DIGITS[char]
            seen = True
        elif char in _CN_UNITS:
            if number == 0:
                number = 1
            section += number * _CN_UNITS[char]
            number = 0
            seen = True
        elif char == "万":
            section += number
            if section == 0:
                section = 1
            total += section * 10000
            section = 0
            number = 0
            seen = True
        else:
            return None
    if not seen:
        return None
    return float(total + section + number)


def _money_value(raw: str, unit: str | None = None) -> float | None:
    number = _cn_to_number(raw)
    if number is None:
        return None
    unit = (unit or "").strip().lower()
    if unit == "万":
        number *= 10000
    elif unit in ("千", "k"):
        number *= 1000
    return number


def _clean_price(value: float | None) -> int | float | None:
    if value is None:
        return None
    rounded = round(float(value), 2)
    if rounded.is_integer():
        return int(rounded)
    return rounded


def _fmt_price(value: float) -> str:
    if float(value).is_integer():
        return f"¥{int(value):,}"
    return f"¥{value:,.2f}"


def _range_has_context(text: str, match: re.Match[str]) -> bool:
    body = match.group(0)
    if any(mark in body for mark in ("元", "块", "¥", "￥")):
        return True
    before = text[max(0, match.start() - 14) : match.start()]
    return bool(re.search(r"(预算|价格|价位|最高|最低|不超过|控制在|封顶|万|千|k|K)", before))


def _extract_price(text: str) -> tuple[Any, Any, list[str], list[tuple[int, int]]]:
    notes: list[str] = []
    spans: list[tuple[int, int]] = []

    valid_ranges: list[tuple[float, float, re.Match[str]]] = []
    for match in _RANGE_RE.finditer(text):
        if not _range_has_context(text, match):
            continue
        low = _money_value(match.group("a"), match.group("au"))
        high = _money_value(match.group("b"), match.group("bu"))
        if low is None or high is None or high <= low:
            continue
        valid_ranges.append((low, high, match))
        spans.append(match.span())

    upper_matches = list(_UPPER_PREFIX_RE.finditer(text)) + list(_UPPER_SUFFIX_RE.finditer(text))
    lower_matches = list(_LOWER_PREFIX_RE.finditer(text)) + list(_LOWER_SUFFIX_RE.finditer(text))
    currency_matches = list(_CURRENCY_RE.finditer(text))
    amount_matches = list(_AMOUNT_RE.finditer(text))

    for collection in (upper_matches, lower_matches, currency_matches, amount_matches):
        for match in collection:
            spans.append(match.span())

    min_price: Any = None
    max_price: Any = None

    if valid_ranges:
        low, high, match = valid_ranges[0]
        min_price, max_price = _clean_price(low), _clean_price(high)
        notes.append(f"价格区间：{_fmt_price(low)} – {_fmt_price(high)}")
        return min_price, max_price, notes, spans

    upper_values = []
    for match in upper_matches:
        value = _money_value(match.group("n"), match.group("u"))
        if value is not None:
            upper_values.append(value)
            tail = match.group(0)
            if "左右" in tail or "上下" in tail:
                notes.append(f"预算「{tail.strip()}」按最高价处理")
    lower_values = []
    for match in lower_matches:
        value = _money_value(match.group("n"), match.group("u"))
        if value is not None:
            lower_values.append(value)

    if upper_values:
        max_price = _clean_price(min(upper_values))
    if lower_values:
        min_price = _clean_price(max(lower_values))

    if max_price is None and min_price is None:
        for match in currency_matches:
            value = _money_value(match.group("n"), match.group("u"))
            if value is not None:
                max_price = _clean_price(value)
                notes.append(f"「{match.group(0).strip()}」按最高价处理")
                break
    if max_price is None and min_price is None:
        for match in amount_matches:
            before = text[max(0, match.start() - 6) : match.start()]
            if re.search(r"(运费|邮费|定金|订金|押金|加价)", before):
                continue
            value = _money_value(match.group("n"), match.group("u"))
            if value is not None and value >= 10:
                max_price = _clean_price(value)
                notes.append(f"「{match.group(0).strip()}」按最高价处理")
                break

    if min_price is not None and max_price is not None and min_price > max_price:
        # 自相矛盾时不要悄悄给出一个错误的区间。
        notes.append("价格上下限互相矛盾，请手动确认")
        min_price = max_price = None
    else:
        if min_price is not None:
            notes.append(f"最低价：{_fmt_price(float(min_price))}")
        if max_price is not None:
            notes.append(f"最高价：{_fmt_price(float(max_price))}")
    return min_price, max_price, notes, spans


def _clean_term(term: str) -> str:
    term = term.strip(" \t\r\n，,。.;；、!！?？\"'“”‘’()（）")
    term = re.sub(r"^(?:有|带|是|为|任何|那种|存在|出现|一个|一台|一点|太)", "", term)
    term = re.sub(r"(?:的|了|啊|哦|呢|吧)$", "", term)
    return term.strip()


def _extract_exclusions(
    text: str,
) -> tuple[list[str], list[tuple[int, int]], list[str]]:
    """Return exclude terms, the character spans to strip, and notes."""
    terms: list[str] = []
    spans: list[tuple[int, int]] = []
    notes: list[str] = []
    blocked = re.compile(r"^(?:要|想|希望|最好|需要|必须|要求|可以|能|而且|并|还有)")

    for sentence in re.finditer(r"[^。；;!！?？\n]+", text):
        chunk = sentence.group(0)
        offset = sentence.start()
        for match in _NEG_RE.finditer(chunk):
            tail = chunk[match.end() :]
            boundary = _POS_BOUNDARY_RE.search(tail)
            comma_boundary = _POS_AFTER_COMMA_RE.search(tail)
            end = len(tail)
            if boundary:
                end = min(end, boundary.start())
            if comma_boundary:
                end = min(end, comma_boundary.start())
            # “不要磕碰，国行”里的“国行”是正面条件，不是排除词。
            for needle in [*_KNOWN_INCLUDE, *_KNOWN_INCLUDE_ALIASES]:
                position = tail.find(needle)
                if 0 < position < end:
                    end = position
            section = tail[:end]
            start_abs = offset + match.start()
            end_abs = offset + match.end() + end
            if section.strip(" ，,、"):
                spans.append((start_abs, end_abs))
            for part in re.split(r"[，,、/]|和|及|与|或者|或", section):
                clean = _clean_term(part)
                if not clean:
                    continue
                if blocked.match(clean):
                    continue
                if clean in _STOP_TERMS:
                    continue
                if 0 < len(clean) <= 16 and clean not in terms:
                    terms.append(clean)

        for match in _ABSENCE_RE.finditer(chunk):
            term = _clean_term(match.group(1))
            if term and term not in terms:
                terms.append(term)
            spans.append((offset + match.start(), offset + match.end()))

    if terms:
        notes.append("排除：" + "、".join(terms))
    return terms, _merge_spans(spans), notes


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    ordered = sorted((max(0, a), max(0, b)) for a, b in spans if b > a)
    merged: list[tuple[int, int]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _blank_spans(text: str, spans: list[tuple[int, int]]) -> str:
    chars = list(text)
    for start, end in spans:
        for index in range(max(0, start), min(len(chars), end)):
            chars[index] = " "
    return "".join(chars)


def _extract_includes_and_areas(
    text: str, exclusion_spans: list[tuple[int, int]]
) -> tuple[list[str], list[str], bool, list[str], list[tuple[int, int]], list[str]]:
    """Find known attributes, explicit must-haves, areas, and soft words."""
    include_terms: list[str] = []
    area_terms: list[str] = []
    notes: list[str] = []
    warnings: list[str] = []
    require_free_shipping = False
    keyword_remove_terms: list[str] = []
    preference_seen = False

    positive_view = _blank_spans(text, exclusion_spans)
    known_pairs = [(term, term) for term in _KNOWN_INCLUDE]
    known_pairs += [(alias, canonical) for alias, canonical in _KNOWN_INCLUDE_ALIASES.items()]
    known_pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
    for needle, canonical in known_pairs:
        for match in re.finditer(re.escape(needle), positive_view, flags=re.IGNORECASE):
            context = positive_view[max(0, match.start() - 7) : match.end() + 7]
            if match.group(0) not in keyword_remove_terms:
                keyword_remove_terms.append(match.group(0))
            if _SOFT_CONTEXT_RE.search(context):
                preference_seen = True
                continue
            if canonical == "包邮":
                require_free_shipping = True
            elif canonical not in include_terms:
                include_terms.append(canonical)

    for match in _POS_MARKER_RE.finditer(positive_view):
        tail = match.group(1)
        for raw_part in re.split(r"[，,、/]|和|及|与|或者|或", tail):
            clean = _clean_term(raw_part)
            clean = re.sub(r"^(?:能|可以|支持|带|有|要)+", "", clean).strip()
            if not clean or len(clean) > 16:
                continue
            if clean == "包邮":
                require_free_shipping = True
                keyword_remove_terms.append(clean)
            elif clean not in include_terms:
                include_terms.append(clean)

    for city in _CITIES:
        if city in positive_view:
            if city not in area_terms:
                area_terms.append(city)

    # “全新” 和 “全新正品” 同时出现时，只留更严格的完整词。
    deduped: list[str] = []
    for term in sorted(include_terms, key=len, reverse=True):
        if any(term != kept and term in kept for kept in deduped):
            continue
        if term not in deduped:
            deduped.append(term)
    include_terms = deduped

    if include_terms:
        notes.append("必须包含：" + "、".join(include_terms))
    if require_free_shipping:
        notes.append("只看包邮")
    if area_terms:
        notes.append("地区：" + "、".join(area_terms))
    if preference_seen:
        warnings.append("描述里有「最好」「希望」这类偏好词，没有设为硬性条件")
    keyword_remove_terms.extend(include_terms)
    keyword_remove_terms.extend(area_terms)
    return (
        include_terms,
        area_terms,
        require_free_shipping,
        notes,
        keyword_remove_terms,
        warnings,
    )


_LEAD_VERB_RE = re.compile(
    r"^(?:请|麻烦|帮我|我)?(?:想要|想收|想买|想找|想蹲|想|求购|收购|求|收|蹲|找|买|要|来)\s*"
)
_MEASURE_RE = re.compile(
    r"^(?:一|两|几)?(?:台|个|部|件|套|只|条|副|瓶|盒|本|张|辆|把|双|支|枚|块|根|份|箱)\s*"
)
_LEFTOVER_PRICE_WORDS_RE = re.compile(
    r"(?:预算|价格|价位|心理价位|心里价位|最高|最低|最多|至少|上限|封顶|"
    r"不超过|不高于|不低于|控制在|以内|以下|以上|左右|上下|起步|包邮|"
    r"必须|一定要|只要|只收|只接受|要求|硬性要求|还行|就行|也可以|都能接受|"
    r"同城|面交|自提|可自提)"
)


def _derive_keyword(
    text: str,
    spans: list[tuple[int, int]],
    include_terms: list[str],
    area_terms: list[str],
) -> str:
    cleaned = _blank_spans(text, _merge_spans(spans))
    # 先删长词，避免 “全新正品” 只删掉 “全新” 后残留 “正品”。
    removable = [term for term in [*include_terms, *area_terms] if term]
    for term in sorted(set(removable), key=len, reverse=True):
        cleaned = re.sub(re.escape(term), " ", cleaned, flags=re.IGNORECASE)
    cleaned = _SOFT_FILLER_RE.sub(" ", cleaned)
    cleaned = _LEFTOVER_PRICE_WORDS_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[，,。.;；:：!！?？~～\-—–_/|]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    # 从 “要国行 / 带发票” 中剩下的连接词（只在单独成词时删）。
    cleaned = re.sub(r"(^|\s)[要带需加](?=\s|$)", r"\1", cleaned).strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    for _ in range(5):
        before = cleaned
        cleaned = cleaned.strip(" 的了吧啊哦呢")
        cleaned = _LEAD_VERB_RE.sub("", cleaned).strip()
        cleaned = _MEASURE_RE.sub("", cleaned).strip()
        cleaned = cleaned.strip(" ，,。.;；:：-—")
        if cleaned == before:
            break

    # A dangling “的/求/自用” tail is noise.
    cleaned = re.sub(r"(?:\s|^)(?:求|自用|有的|谢谢|谢了|麻烦了|拜托)\s*$", "", cleaned).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:120].strip()


def parse_requirement(text: str) -> dict[str, Any]:
    """Parse a free-form requirement into editable structured fields."""
    original = (text or "").strip()
    normalized = unicodedata.normalize("NFKC", original).strip()
    empty: dict[str, Any] = {
        "keyword": "",
        "min_price": None,
        "max_price": None,
        "include_terms": [],
        "exclude_terms": [],
        "area_terms": [],
        "require_free_shipping": False,
        "notes": [],
        "warnings": [],
    }
    if not normalized:
        empty["warnings"] = ["先写一句需求描述，再点识别。"]
        return empty

    min_price, max_price, price_notes, price_spans = _extract_price(normalized)
    exclude_terms, exclusion_spans, exclusion_notes = _extract_exclusions(normalized)
    (
        include_terms,
        area_terms,
        require_free_shipping,
        include_notes,
        keyword_remove_terms,
        warnings,
    ) = _extract_includes_and_areas(normalized, exclusion_spans)

    keyword = _derive_keyword(
        normalized,
        [*price_spans, *exclusion_spans],
        keyword_remove_terms,
        area_terms,
    )
    notes = [*price_notes, *include_notes, *exclusion_notes]
    if not keyword:
        warnings.append("没能从描述里提取出关键词，请手动填写搜索关键词。")
    if min_price is None and max_price is None:
        warnings.append("没有识别到预算，可以手动填写价格区间。")

    return {
        "keyword": keyword,
        "min_price": min_price,
        "max_price": max_price,
        "include_terms": include_terms,
        "exclude_terms": exclude_terms,
        "area_terms": area_terms,
        "require_free_shipping": require_free_shipping,
        "notes": notes,
        "warnings": warnings,
    }
