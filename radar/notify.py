"""Notification channels. Everything goes straight from this Mac; no server."""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


USER_AGENT = "XianyuRadar/0.1 (local personal monitor)"


def _format_price(price: Any) -> str:
    try:
        number = float(price)
    except (TypeError, ValueError):
        return "价格未知"
    if number.is_integer():
        return f"¥{int(number):,}"
    return f"¥{number:,.2f}"


def hit_summary(hit: dict[str, Any]) -> str:
    parts = [_format_price(hit.get("price")), str(hit.get("title") or "").strip()]
    area = str(hit.get("area") or "").strip()
    if area:
        parts.append(area)
    task_name = str(hit.get("task_name") or "").strip()
    if task_name:
        parts.append(f"来自「{task_name}」")
    return " · ".join(part for part in parts if part)


def _post_json(url: str, payload: dict[str, Any], timeout: float = 10) -> tuple[bool, str]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(2000).decode("utf-8", "replace")
            status = response.status
    except urllib.error.HTTPError as error:
        body = error.read(1000).decode("utf-8", "replace")
        return False, f"HTTP {error.code}: {body[:200]}"
    except Exception as error:  # noqa: BLE001 - surfaced to the local UI
        return False, str(error)
    if status < 200 or status >= 300:
        return False, f"HTTP {status}: {body[:200]}"
    try:
        parsed = json.loads(body)
    except ValueError:
        return True, ""
    if isinstance(parsed, dict):
        code = parsed.get("code", parsed.get("errcode"))
        if code not in (None, 0):
            return False, str(parsed.get("msg") or parsed.get("errmsg") or parsed)[:200]
    return True, ""


def send_macos(title: str, message: str) -> tuple[bool, str]:
    if sys.platform != "darwin":
        return False, "系统通知只在 macOS 上可用"
    clean_title = title.replace("\n", " ").replace("\r", " ")[:120]
    clean_message = message.replace("\n", " ").replace("\r", " ")[:300]
    script = (
        f"display notification {json.dumps(clean_message, ensure_ascii=False)} "
        f"with title {json.dumps(clean_title, ensure_ascii=False)} "
        'sound name "Glass"'
    )
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except Exception as error:  # noqa: BLE001
        return False, str(error)
    if result.returncode != 0:
        return False, (result.stderr or "osascript 调用失败").strip()[:200]
    return True, ""


def send_bark(
    base: str,
    title: str,
    body: str,
    url: str | None = None,
    *,
    timeout: float = 10,
) -> tuple[bool, str]:
    """Bark: base is copied from the app, e.g. https://api.day.app/your_key."""
    base = (base or "").strip()
    if not base.startswith(("http://", "https://")):
        return False, "Bark 地址需要以 http(s):// 开头"
    parts = urllib.parse.urlsplit(base)
    path = parts.path.rstrip("/") + "/" + urllib.parse.quote(title, safe="") + "/" + (
        urllib.parse.quote(body, safe="")
    )
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    if url:
        query.append(("url", url))
    query.append(("group", "闲鱼雷达"))
    final = urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, path, urllib.parse.urlencode(query), "")
    )
    request = urllib.request.Request(final, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body_text = response.read(1000).decode("utf-8", "replace")
            if response.status < 200 or response.status >= 300:
                return False, f"HTTP {response.status}"
    except urllib.error.HTTPError as error:
        return False, f"HTTP {error.code}: {error.read(300).decode('utf-8', 'replace')[:200]}"
    except Exception as error:  # noqa: BLE001
        return False, str(error)
    try:
        parsed = json.loads(body_text)
    except ValueError:
        return True, ""
    if isinstance(parsed, dict) and parsed.get("code") not in (None, 200, 0):
        return False, str(parsed.get("message") or parsed)[:200]
    return True, ""


def _batch_text(hits: list[dict[str, Any]], limit: int = 8) -> str:
    lines: list[str] = []
    if len(hits) == 1:
        lines.append(f"闲鱼上新：{hit_summary(hits[0])}")
        url = hits[0].get("url")
        if url:
            lines.append(str(url))
        return "\n".join(lines)
    lines.append(f"闲鱼上新：发现 {len(hits)} 件符合条件的新品")
    for index, hit in enumerate(hits[:limit], 1):
        lines.append(f"{index}. {hit_summary(hit)}")
    if len(hits) > limit:
        lines.append(f"……还有 {len(hits) - limit} 件，打开闲鱼雷达查看")
    return "\n".join(lines)


def notify_hits(settings: dict[str, str], hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Send the configured push channels. Returns one result per attempted channel."""
    results: list[dict[str, Any]] = []
    if not hits:
        return results
    text = _batch_text(hits)
    single = hits[0] if len(hits) == 1 else None

    if settings.get("notify_macos", "1") == "1" and sys.platform == "darwin":
        if single is not None:
            body = hit_summary(single).replace(f" · 来自「{single.get('task_name', '')}」", "")
            ok, error = send_macos("闲鱼上新", body)
        else:
            titles = "；".join(str(hit.get("title", ""))[:28] for hit in hits[:3])
            ok, error = send_macos("闲鱼上新", f"发现 {len(hits)} 件符合条件的新品：{titles}")
        results.append({"channel": "macos", "ok": ok, "error": error})

    bark_base = (settings.get("bark_url") or "").strip()
    if bark_base:
        for index, hit in enumerate(hits[:5]):
            body = hit_summary(hit)
            ok, error = send_bark(bark_base, "闲鱼上新", body, hit.get("url"))
            results.append({"channel": "bark", "ok": ok, "error": error})
            if not ok:
                break
        if len(hits) > 5:
            ok, error = send_bark(
                bark_base, "闲鱼上新", f"还有 {len(hits) - 5} 件新品，打开闲鱼雷达查看"
            )
            results.append({"channel": "bark", "ok": ok, "error": error})

    feishu = (settings.get("feishu_webhook") or "").strip()
    if feishu:
        ok, error = _post_json(
            feishu,
            {"msg_type": "text", "content": {"text": text}},
        )
        results.append({"channel": "feishu", "ok": ok, "error": error})

    wecom = (settings.get("wecom_webhook") or "").strip()
    if wecom:
        ok, error = _post_json(
            wecom,
            {"msgtype": "text", "text": {"content": text}},
        )
        results.append({"channel": "wecom", "ok": ok, "error": error})

    return results


def send_test_notification(settings: dict[str, str]) -> list[dict[str, Any]]:
    """Send a short test through every configured channel."""
    results: list[dict[str, Any]] = []
    title = "闲鱼雷达测试通知"
    message = "如果你看到这条，提醒渠道就配好了。"

    if settings.get("notify_macos", "1") == "1" and sys.platform == "darwin":
        ok, error = send_macos(title, message)
        results.append({"channel": "macos", "ok": ok, "error": error})
    if (settings.get("bark_url") or "").strip():
        ok, error = send_bark(settings["bark_url"].strip(), title, message)
        results.append({"channel": "bark", "ok": ok, "error": error})
    if (settings.get("feishu_webhook") or "").strip():
        ok, error = _post_json(
            settings["feishu_webhook"].strip(),
            {"msg_type": "text", "content": {"text": f"{title}：{message}"}},
        )
        results.append({"channel": "feishu", "ok": ok, "error": error})
    if (settings.get("wecom_webhook") or "").strip():
        ok, error = _post_json(
            settings["wecom_webhook"].strip(),
            {"msgtype": "text", "text": {"content": f"{title}：{message}"}},
        )
        results.append({"channel": "wecom", "ok": ok, "error": error})
    return results
