"""Boundary redaction and a deliberately small read-only operation set."""
from __future__ import annotations

import json
import logging
import os
import re
from urllib.parse import urlsplit, urlunsplit

SENSITIVE_KEY = re.compile(r"(?:password|passwd|secret|token|cookie|authorization|api[_-]?key|license[_-]?key|credential|capability)", re.I)
UNSAFE_TOOLS = {"browser_run_code_unsafe", "run_code_unsafe", "browser_run_code"}
REDACTED = "[REDACTED]"
_audit_logger = logging.getLogger("cloakbrowser.audit")
_audit_logger.setLevel(logging.INFO)
if not _audit_logger.handlers:
    _audit_logger.addHandler(logging.StreamHandler())
_audit_logger.propagate = False


def redact_text(value: str, extra: tuple[str, ...] = ()) -> str:
    for key, secret in os.environ.items():
        if SENSITIVE_KEY.search(key) and len(secret) >= 8:
            value = value.replace(secret, REDACTED)
    for secret in extra:
        if secret:
            value = value.replace(secret, REDACTED)
    value = re.sub(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+", r"\1 [REDACTED]", value)
    value = re.sub(r"(?i)((?:set-cookie|cookie|authorization)\s*:\s*)[^\r\n]+", r"\1[REDACTED]", value)
    value = re.sub(r'''(?i)((?:password|passwd|secret|token|access_token|refresh_token|id_token|api[_-]?key|capability)["']?\s*[:=]\s*["']?)[^\s"'&,;}<]+''', r"\1[REDACTED]", value)
    value = re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b", REDACTED, value)
    value = re.sub(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@", r"\1[REDACTED]@", value)
    return value


def safe_url(value: str) -> str:
    """Session listings never expose URL credentials, query parameters or fragments."""
    try:
        parts = urlsplit(value)
        if parts.scheme in {"data", "javascript"}:
            return parts.scheme + ":[content omitted]"
        host = parts.netloc.rsplit("@", 1)[-1]
        return redact_text(urlunsplit((parts.scheme, host, parts.path, "", "")))
    except ValueError:
        return "[invalid URL omitted]"


def redact(value, extra: tuple[str, ...] = ()):
    if isinstance(value, dict):
        return {key: REDACTED if SENSITIVE_KEY.search(key) else redact(item, extra) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item, extra) for item in value]
    return redact_text(value, extra) if isinstance(value, str) else value


def sanitize_result(result, extra: tuple[str, ...] = ()):
    for item in result.content:
        if getattr(item, "type", None) == "text":
            item.text = redact_text(item.text, extra)
    if result.structured_content is not None:
        result.structured_content = redact(result.structured_content, extra)
    if result.meta is not None:
        result.meta = redact(result.meta, extra)
    return result


def read_operation(name: str, args: dict) -> bool:
    if name in {"cloakbrowser_binary_info", "cloakbrowser_bridge_info"}:
        return True
    if name == "browser_tabs":
        return args.get("action") == "list"
    if name == "browser_snapshot":
        return not args.get("filename")
    if name == "browser_evaluate":
        return read_projection(args) is not None
    return False


def read_projection(args: dict) -> str | None:
    # Do NOT try to prove arbitrary JavaScript safe. These expressions are
    # answered from tab metadata and never evaluated in the page.
    if any(key != "function" for key in args):
        return None
    expression = re.sub(r"\s+", "", str(args.get("function", ""))).rstrip(";")
    return {
        "()=>location.href": "url", "()=>window.location.href": "url",
        "()=>document.title": "title",
        "()=>({url:location.href,title:document.title})": "page",
    }.get(expression)


def audit(event: str, **fields) -> None:
    # Callers pass identifiers/operation names only, never arguments or results.
    _audit_logger.info(json.dumps({"event": event, **fields}, sort_keys=True))
