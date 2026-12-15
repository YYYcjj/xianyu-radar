"""Parse the Xianyu search API response and decide whether an item matches."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo


SHANGHAI = ZoneInfo("Asia/Shanghai")


def normalize(text: Any) -> str:
    """Case/space/width-insensitive form used for term matching."""
    value = unicodedata.normalize("NFKC", str(text or "")).lower()
    return re.sub(r"\s+", "", value)


def split_terms(value: Any) -> list[str]:
    """Accept a string or list and return clean, de-duplicated terms."""
    if value is None:
        return []
    if isinstance(value, str):
        raw = re.split(r"[,，、;；\n]+", value)
    else:
        raw = []
        for entry in value:
            raw.extend(re.split(r"[,，、;；\n]+", str(entry)))
    result: list[str] = []
    seen: set[str] = set()
    for token in raw:
        clean = token.strip()
        if not clean or clean in seen:
            continue
        seen.add(clean)
        result.append(clean[:80])
    return result


def _price_from_parts(parts: Any) -> float | None:
    if not isinstance(parts, list):
        return None
    text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
    text = text.replace("当前价", "").replace(",", "").strip()
    match = re.search(r"(\d+(?:\.\d+)?)\s*(万)?", text)
    if not match:
        return None
    try:
        number = float(match.group(1))
    except ValueError:
        return None
    if match.group(2) == "万":
        number *= 10000
    return round(number, 2)


def _extract_tags(main: dict[str, Any]) -> list[str]:
    tags: list[str] = []
    fish_tags = main.get("fishTags")
    if isinstance(fish_tags, dict):
        for group in fish_tags.values():
            if not isinstance(group, dict):
                continue
            for tag in group.get("tagList") or []:
                if not isinstance(tag, dict):
                    continue
                data = tag.get("data")
                content = data.get("content") if isinstance(data, dict) else None
                content = content or tag.get("content") or tag.get("text")
                if content:
                    tags.append(str(content).strip())
    return [tag for tag in dict.fromkeys(tags) if tag]


def _timestamp_to_iso(raw: Any) -> str | None:
    try:
        value = float(str(raw))
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    # Xianyu's search API reports milliseconds.
    if value > 10_000_000_000:
        value /= 1000
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc).astimezone(SHANGHAI).isoformat(
            timespec="seconds"
        )
    except (OverflowError, OSError, ValueError):
        return None


def _absolute_url(raw: Any) -> str:
    url = str(raw or "").strip()
    if not url:
        return ""
    if url.startswith("fleamarket://"):
        url = "https://www.goofish.com/" + url[len("fleamarket://") :]
    if url.startswith("//"):
        url = "https:" + url
    if not (url.startswith("https://") or url.startswith("http://")):
        return ""
    return url


def parse_search_payload(payload: Any) -> list[dict[str, Any]]:
    """Turn a mtop.taobao.idlemtopsearch.pc.search response into item dicts.

    The response shape has changed before. Every field is optional and malformed
    rows are skipped rather than failing the whole poll.
    """
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if isinstance(data, str):
        import json

        try:
            data = json.loads(data)
        except ValueError:
            data = {}
    if not isinstance(data, dict):
        return []
    result_list = data.get("resultList") or []
    if not isinstance(result_list, list):
        return []

    items: list[dict[str, Any]] = []
    for entry in result_list:
        try:
            main = entry["data"]["item"]["main"]
            if not isinstance(main, dict):
                continue
            ex = main.get("exContent") or {}
            if not isinstance(ex, dict):
                continue
            title = str(ex.get("title") or "").strip()
            item_id = str(ex.get("itemId") or ex.get("id") or "").strip()
            args = ((main.get("clickParam") or {}).get("args")) or {}
            if not isinstance(args, dict):
                args = {}
            if not item_id:
                raw_target = str(main.get("targetUrl") or "")
                match = re.search(r"[?&](?:id|itemId)=(\d+)", raw_target)
                item_id = match.group(1) if match else ""
            if not item_id or not title:
                continue
            url = _absolute_url(main.get("targetUrl")) or (
                f"https://www.goofish.com/item?id={item_id}"
            )
            tags = _extract_tags(ex)
            for extra_tag in _extract_tags(main):
                if extra_tag not in tags:
                    tags.append(extra_tag)
            if str(args.get("tag") or "") == "freeship" and "包邮" not in tags:
                tags.append("包邮")
            image_url = _absolute_url(ex.get("picUrl") or ex.get("picUrl2"))
            price = _price_from_parts(ex.get("price"))
            ori_price = _price_from_parts(ex.get("oriPrice"))
            area = str(ex.get("area") or "").strip()
            seller = str(ex.get("userNickName") or "").strip()
            publish_time = _timestamp_to_iso(args.get("publishTime"))
            want_count = args.get("wantNum")
            items.append(
                {
                    "item_id": item_id,
                    "title": title,
                    "price": price,
                    "original_price": ori_price,
                    "area": area,
                    "seller": seller,
                    "url": url,
                    "image_url": image_url,
                    "tags": tags,
                    "published_at": publish_time,
                    "want_count": want_count,
                    "free_shipping": (
                        str(args.get("tag") or "") == "freeship"
                        or "包邮" in tags
                        or "包邮" in title
                    ),
                }
            )
        except (KeyError, TypeError, ValueError):
            continue
    return items


def _contains_any(haystack: str, terms: Iterable[str]) -> bool:
    return any(normalize(term) and normalize(term) in haystack for term in terms)


def estimate_spread(task: dict[str, Any], price: Any) -> float | None:
    """User-estimated net spread: expected resale price - buy price - other costs.

    ``resale_price`` is a reference number entered by the user. The public
    Xianyu search result only carries an asking price, not a transaction price.
    """
    resale = task.get("resale_price")
    if resale is None or resale == "" or price is None or price == "":
        return None
    try:
        return float(resale) - float(price) - float(task.get("extra_cost") or 0)
    except (TypeError, ValueError):
        return None


def match_item(task: dict[str, Any], item: dict[str, Any]) -> bool:
    """Apply the task's local filters to one parsed search result."""
    price = item.get("price")
    min_price = task.get("min_price")
    max_price = task.get("max_price")
    if min_price is not None and (price is None or price < float(min_price)):
        return False
    if max_price is not None and (price is None or price > float(max_price)):
        return False
    min_spread = task.get("min_spread")
    if min_spread is not None:
        spread = estimate_spread(task, price)
        if spread is None or spread < float(min_spread):
            return False

    haystack = normalize(item.get("title", "") + " " + " ".join(item.get("tags") or []))
    for term in task.get("include_terms") or []:
        if normalize(term) not in haystack:
            return False
    for term in task.get("exclude_terms") or []:
        if normalize(term) and normalize(term) in haystack:
            return False
    if task.get("require_free_shipping") and not item.get("free_shipping"):
        return False
    area_terms = task.get("area_terms") or []
    if area_terms:
        area = normalize(item.get("area", ""))
        if not any(normalize(term) in area for term in area_terms if normalize(term)):
            return False
    return True


def reason_not_matched(task: dict[str, Any], item: dict[str, Any]) -> str:
    """Short human-readable reason, handy for tests and debugging."""
    price = item.get("price")
    if task.get("min_price") is not None and (price is None or price < float(task["min_price"])):
        return "低于最低价"
    if task.get("max_price") is not None and (price is None or price > float(task["max_price"])):
        return "高于最高价"
    if task.get("min_spread") is not None:
        spread = estimate_spread(task, price)
        if spread is None:
            return "缺少价格，无法估算差价"
        if spread < float(task["min_spread"]):
            return "预估净差价不够"
    haystack = normalize(item.get("title", "") + " " + " ".join(item.get("tags") or []))
    for term in task.get("include_terms") or []:
        if normalize(term) not in haystack:
            return f"缺少包含词「{term}」"
    for term in task.get("exclude_terms") or []:
        if normalize(term) in haystack:
            return f"命中排除词「{term}」"
    if task.get("require_free_shipping") and not item.get("free_shipping"):
        return "不包邮"
    if task.get("area_terms") and not any(
        normalize(term) in normalize(item.get("area", "")) for term in task["area_terms"]
    ):
        return "地区不符"
    return ""
