"""The collector's log redactor, passed to configure_logging(redact=...) in app.main.

Three things must never reach a log line, whatever level or format is configured:

- The Sense access token. The realtime WebSocket URL carries it as `?access_token=...`
  (Sense reads it there), and the websockets library logs that request line at DEBUG.
  LOG_LEVEL=DEBUG or a LOG_MODULE_LEVELS override would otherwise print the live token. The
  REST calls send it as `Authorization: Bearer ...`, which an exception message can quote.
- The InfluxDB token. Every write sends it as `Authorization: Token ...`, and a gateway's answer,
  or the HTTP client's error about a malformed one, can quote that header. It is known by its
  scheme word and a value of 16 characters or more, so "the token has write access" stays.
- Control characters from remote data. Sense device names are user-editable; with
  LOG_FORMAT=text a newline in one forges a whole log line, and an ANSI escape drives the
  terminal reading `docker logs`. JSON itself escapes only the C0 range: DEL and the 8-bit C1
  controls would be written as they are.

The module calls this on the envelope and, separately, on the caller's fields, each as a flat
dict; it fails closed if this raises, so it must not.
"""

import re
from collections.abc import Mapping
from typing import Any

_TOKEN = re.compile(r"(access_token=)[^&\s\"'<>]+")
# A scheme word is matched inside a longer one: an encoded header reads `%20Token%20...`, an
# error's repr `\tToken ...`. The separator is possessive, so a long run of them stores nothing.
_SEPARATOR = r"(?:\s|%20|\+)++[\"'\\]*"
_VALUE = r"[^\s\"'<>,;}\]]"
_BEARER = re.compile(rf"(bearer{_SEPARATOR}){_VALUE}+", re.IGNORECASE)
_INFLUX = re.compile(rf"(token{_SEPARATOR}){_VALUE}{{16,}}", re.IGNORECASE)
# C0, DEL and C1, plus the Unicode line and paragraph separators: str.splitlines() and many
# log viewers break lines on U+2028/U+2029/NEL too, and U+009B is an 8-bit CSI. A lone
# surrogate (valid in JSON, not in UTF-8) would make the whole line fail to encode and vanish.
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f  \ud800-\udfff]")
# Formatted tracebacks and stacks are multi-line by construction, so their newlines and tabs stay;
# the logging module keeps them inside their own record (escaped in JSON, indented in text mode).
# Every other control character in them is escaped: an exception message can quote remote text.
_CONTROL_IN_BLOCK = re.compile(rf"(?![\n\t]){_CONTROL.pattern}")
_MULTILINE = frozenset({"exception", "stack"})


def _escape(match: re.Match[str]) -> str:
    return f"\\x{ord(match.group()):02x}"


def hide_tokens(text: str) -> str:
    """`text` with the value of every access, bearer and InfluxDB token redacted."""
    for pattern in (_TOKEN, _BEARER, _INFLUX):
        text = pattern.sub(r"\1[REDACTED]", text)
    return text


def _clean(key: str, value: Any) -> Any:
    if not isinstance(value, str):
        return value
    value = hide_tokens(value)
    control = _CONTROL_IN_BLOCK if key in _MULTILINE else _CONTROL
    return control.sub(_escape, value)


def redact(line: Mapping[str, Any]) -> dict[str, Any]:
    """`line` with every token removed and control characters escaped."""
    return {key: _clean(key, value) for key, value in line.items()}
