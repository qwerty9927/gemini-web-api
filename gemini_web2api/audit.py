"""Thread-safe JSONL audit logging for /v1/chat/completions."""
import json
import os
import re
import threading
import time

from .config import CONFIG
from .gemini import log

_audit_lock = threading.Lock()
_BASE64_DATA_URL_RE = re.compile(r"data:[^;\s\"']*;base64,[A-Za-z0-9+/=]+")


def truncate_words(text: str, limit: int = 1000) -> tuple:
    """Truncate text to at most `limit` whitespace-delimited words.

    Returns (truncated_text, original_word_count, was_truncated).
    """
    text = "" if text is None else str(text)
    words = text.split()
    word_count = len(words)
    if limit is None or limit <= 0 or word_count <= limit:
        return text, word_count, False
    return " ".join(words[:limit]) + " ... [truncated]", word_count, True


def _sanitize_image_url(url: str) -> str:
    if not isinstance(url, str) or not url:
        return "[image]"
    if url.startswith("data:"):
        return "[base64 image omitted]"
    return f"[image: {url}]"


def _sanitize_content_part(part) -> str:
    if isinstance(part, str):
        return _BASE64_DATA_URL_RE.sub("[base64 image omitted]", part)
    if not isinstance(part, dict):
        return ""
    part_type = part.get("type")
    if part_type in ("text", "input_text"):
        return _BASE64_DATA_URL_RE.sub("[base64 image omitted]", part.get("text", ""))
    if part_type == "image_url":
        image_url = part.get("image_url", {})
        url = image_url.get("url") if isinstance(image_url, dict) else image_url
        return _sanitize_image_url(url)
    if part_type in ("input_image", "image"):
        image_url = part.get("image_url") or part.get("url")
        if isinstance(image_url, dict):
            return _sanitize_image_url(image_url.get("url"))
        if image_url:
            return _sanitize_image_url(image_url)
        if part.get("data") or part.get("base64"):
            return "[base64 image omitted]"
        return "[image]"
    return ""


def sanitize_chat_request(req: dict, raw_body: bytes = None) -> str:
    """Format and sanitize a /v1/chat/completions request for audit logging."""
    if not isinstance(req, dict):
        if raw_body:
            raw_text = raw_body.decode("utf-8", errors="replace")
            return _BASE64_DATA_URL_RE.sub("[base64 image omitted]", raw_text)
        return ""

    lines = []
    tools = req.get("tools")
    if isinstance(tools, list) and tools:
        tool_names = []
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            fn = tool.get("function", tool) if tool.get("type") == "function" else tool
            name = fn.get("name") or tool.get("name")
            if name:
                tool_names.append(str(name))
        if tool_names:
            lines.append(f"[tools]: {', '.join(tool_names)}")

    for msg in req.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if isinstance(content, list):
            content_text = " ".join(
                part_text for part_text in (_sanitize_content_part(p) for p in content) if part_text
            )
        elif content is None:
            content_text = ""
        else:
            content_text = _BASE64_DATA_URL_RE.sub("[base64 image omitted]", str(content))

        if role == "assistant" and msg.get("tool_calls"):
            calls_desc = []
            for tc in msg["tool_calls"]:
                if isinstance(tc, dict):
                    fn = tc.get("function", {})
                    calls_desc.append(f"{fn.get('name', '')}({fn.get('arguments', '{}')})")
            if calls_desc:
                suffix = f" [tool_calls: {', '.join(calls_desc)}]"
                content_text = f"{content_text}{suffix}" if content_text else suffix.strip()

        if role == "tool" and msg.get("name"):
            lines.append(f"[tool:{msg.get('name')}]: {content_text}")
        else:
            lines.append(f"[{role}]: {content_text}")

    return "\n".join(lines)


def format_chat_response(text: str, tool_calls: list = None) -> str:
    """Format assistant response text and any tool calls into a single string."""
    parts = []
    if text:
        parts.append(str(text))
    if tool_calls:
        parts.append(f"[tool_calls]: {json.dumps(tool_calls, ensure_ascii=False)}")
    return "\n".join(parts)


def write_chat_audit_log(
    *,
    request_id: str,
    client_ip: str,
    requested_model: str,
    resolved_model: str,
    stream: bool,
    status: int,
    duration_ms: int,
    request_text: str,
    response_text: str,
    tool_calls: list = None,
    error: str = None,
) -> None:
    """Append one thread-safe JSONL audit entry for /v1/chat/completions."""
    if not CONFIG.get("audit_log_enabled", False):
        return
    log_path = CONFIG.get("audit_log_file")
    if not log_path:
        return

    limit = CONFIG.get("audit_log_word_limit", 1000)
    req_trimmed, req_words, req_truncated = truncate_words(request_text, limit)
    resp_trimmed, resp_words, resp_truncated = truncate_words(response_text, limit)

    entry = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "request_id": request_id,
        "client_ip": client_ip,
        "endpoint": "/v1/chat/completions",
        "requested_model": requested_model,
        "resolved_model": resolved_model,
        "stream": bool(stream),
        "status": status,
        "duration_ms": duration_ms,
        "word_limit": limit,
        "request": req_trimmed,
        "request_words": req_words,
        "request_truncated": req_truncated,
        "response": resp_trimmed,
        "response_words": resp_words,
        "response_truncated": resp_truncated,
    }
    if tool_calls:
        entry["tool_calls"] = [
            tc.get("function", {}).get("name", "")
            for tc in tool_calls
            if isinstance(tc, dict)
        ]
    if error:
        entry["error"] = error

    try:
        parent = os.path.dirname(log_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with _audit_lock:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception as e:
        log(f"Audit log write failed: {e}")
