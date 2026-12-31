# luxarch:logging-writer-contract asset v2 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit logging-writer-contract`.
"""What writes a line, what its redactor sees and which header values it never holds, asked of your copy of the logging module:
the part of its contract beside `luxarch --emit logging-contract`.

`luxarch --emit logging-contract --update <your contract>` writes this file beside it as
`test_logging_writer.py`, with the same module named on its one EDIT THIS line. A library puts a stream handler
on its own logger, at import or later, and that line would leave the process as bare text no redactor
saw. These tests pin that:

- a stream or file handler on a library's logger writes nothing: the record goes to the module's
  handler, through the redactor, `propagate` off or not;
- a handler that collects in memory still receives its records;
- a logger with no handler and `propagate` off stays off below a warning;
- a server's access log goes through the module, and one the server turned off stays off;
- a root logger something else has reconfigured dispatches as the standard library does;
- the value of `set-cookie`, `cookie`, `authorization`, `proxy-authorization` or `x-api-key` in a
  logged mapping or list of pairs is written as `[withheld]`, in both formats, nested too, while a
  plain string that holds such a word is written as passed;
- a redactor (`configure_logging(redact=)`) sees every field, one that is not plain text as the text the
  line writes for it, and a line it fails on is written without its content, never as passed; a record
  that cannot be written is reported on stderr by logger, file, line and error type only, with a
  redactor or without (its arguments are what a caller forgot to place), and a stderr that is gone
  never raises out of the log call;
- `LOG_LEVEL`, `levels=` and `LOG_MODULE_LEVELS` set the levels, and a malformed one is skipped;
- `extra=` may use any name; `environment`, a stack and what JSON cannot hold are written;
- the `input_value=` of pydantic's own wording is cut from any text;
- an HTTP client's error that quotes the server's response is withheld, keeping its type and status,
  and text already holding the response is written only up to it.

Edit nothing else. A failure here is the module's contract broken, not a test to adapt.
"""

from __future__ import annotations

import importlib
import io
import json
import logging
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

# --- EDIT THIS: where your copy of the emitted logging module is imported from. ---
LOGGING_MODULE = "app.core.logging_config"

# The stdlib methods the module replaces; named so the restore reads as what it is.
_REPLACED = ("makeRecord", "callHandlers")
_QUOTED = "quoted-from-the-caller"


@pytest.fixture(autouse=True)
def _restored() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    stock = {name: getattr(logging.Logger, name) for name in _REPLACED}
    try:
        yield
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
        for name, method in stock.items():
            setattr(logging.Logger, name, method)


@pytest.fixture(autouse=True)
def _json_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_FORMAT", "json")


def _configure(**options: Any) -> None:
    module = importlib.import_module(LOGGING_MODULE)
    module.configure_logging(service="contract", version="1", **options)


def _scrub(part: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v.replace(_QUOTED, "[scrubbed]") if isinstance(v, str) else v
        for k, v in part.items()
    }


class _Probe(logging.Handler):
    """Keeps the records; formatting is the test's to do."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class _Rig:
    """The module configured as a test asks, and the lines its formatter writes for one logger."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.log = logging.getLogger("luxarch.logging_writer_contract.rig")
        self.probe = _Probe()
        monkeypatch.setattr(self.log, "handlers", [self.probe])

    def configure(self, text: bool = False, **options: Any) -> None:
        self.monkeypatch.setenv("LOG_FORMAT", "text" if text else "json")
        _configure(**options)

    def lines(self) -> list[str]:
        formatter = logging.getLogger().handlers[0].formatter
        assert formatter is not None
        return [formatter.format(r) for r in self.probe.records]

    def json_lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.lines()]


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> _Rig:
    return _Rig(monkeypatch)


class _Unprintable:
    """A value whose `str()` and `repr()` both raise."""

    def __str__(self) -> str:
        raise LookupError("no text")

    __repr__ = __str__


def _library(
    monkeypatch: pytest.MonkeyPatch, name: str, handler: logging.Handler
) -> logging.Logger:
    """A library's logger with a handler of its own and `propagate` off, undone after the test."""
    log = logging.getLogger(f"luxarch.logging_writer_contract.{name}")
    monkeypatch.setattr(log, "handlers", [handler])
    monkeypatch.setattr(log, "propagate", False)
    return log


@pytest.mark.parametrize("kind", ["stream", "file"])
def test_a_librarys_own_handler_writes_nothing_and_the_module_writes_the_line(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    kind: str,
) -> None:
    path = tmp_path / "library.log"
    with path.open("w", encoding="utf-8") as stream:
        own: logging.Handler = (
            logging.StreamHandler(stream)
            if kind == "stream"
            else logging.FileHandler(tmp_path / "library.log", delay=True)
        )
        _configure(redact=_scrub)
        _library(monkeypatch, kind, own).warning("token %s", _QUOTED)
        own.close()
    assert path.read_text(encoding="utf-8") == ""
    (line,) = capsys.readouterr().out.splitlines()
    assert _QUOTED not in line and json.loads(line)["message"].startswith("token ")


def test_a_handler_that_collects_in_memory_still_receives_its_records(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    kept = io.StringIO()
    own = logging.StreamHandler(kept)
    own.setLevel(logging.WARNING)
    _configure()
    log = _library(monkeypatch, "memory", own)
    log.setLevel(logging.DEBUG)
    log.info("below the handler's level")
    log.warning("captured")
    assert kept.getvalue() == "captured\n"
    assert capsys.readouterr().out == ""


def test_a_logger_turned_off_stays_off_but_for_a_warning_the_module_writes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _configure()
    log = _library(monkeypatch, "off", logging.NullHandler())
    log.handlers.clear()
    log.setLevel(logging.DEBUG)
    log.info("off")
    log.warning("seen")
    (line,) = capsys.readouterr().out.splitlines()
    assert json.loads(line)["message"] == "seen"


def test_a_root_logger_reconfigured_since_dispatches_as_the_standard_library_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure()
    path = tmp_path / "library.log"
    with path.open("w", encoding="utf-8") as stream:
        logging.getLogger().handlers[:] = []
        _library(monkeypatch, "stock", logging.StreamHandler(stream)).warning("own")
    assert path.read_text(encoding="utf-8") == "own\n"


@pytest.mark.parametrize("name", ["uvicorn.access", "gunicorn.access"])
def test_an_access_log_goes_through_the_module_unless_the_server_turned_it_off(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    server = logging.getLogger(name)
    monkeypatch.setattr(server, "handlers", [logging.NullHandler()])
    monkeypatch.setattr(server, "propagate", False)
    _configure()
    assert server.handlers == [] and server.propagate is True
    server.propagate = False  # no handler and no propagation: `--no-access-log`
    _configure()
    assert server.handlers == [] and server.propagate is False


# ── the redactor ──


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_a_redactor_sees_every_field_as_the_line_writes_it(
    rig: _Rig, text: bool
) -> None:
    rig.configure(text=text, redact=_scrub)
    rig.log.warning(
        "token %s",
        _QUOTED,
        extra={
            "in_list": [_QUOTED, 1],
            "in_error": RuntimeError(_QUOTED),
            "nan": float("nan"),
            "count": 0.5,
            "nothing": None,
            "left_alone": [1, 2],
            "unprintable": _Unprintable(),
        },
    )
    (line,) = rig.lines()
    assert _QUOTED not in line and line.count("[scrubbed]") == 3
    assert "_Unprintable object at" in line
    if not text:
        fields = json.loads(line)["attributes"]
        assert fields["in_list"] == '["[scrubbed]", 1]'
        assert fields["in_error"] == "[scrubbed]"
        assert fields["left_alone"] == [1, 2] and fields["count"] == 0.5


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_a_line_with_no_fields_goes_through_the_redactor(rig: _Rig, text: bool) -> None:
    rig.configure(text=text, redact=_scrub)
    rig.log.warning("token %s", _QUOTED)
    (line,) = rig.lines()
    assert "token [scrubbed]" in line and _QUOTED not in line


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_a_redactor_may_drop_and_add_a_field_it_is_shown_as_text(
    rig: _Rig, text: bool
) -> None:
    def redact(part: dict[str, Any]) -> dict[str, Any]:
        if isinstance(part.get("ids"), str):
            return {"ids_withheld": "yes"}
        return part

    rig.configure(text=text, redact=redact)
    rig.log.warning("batch", extra={"ids": [_QUOTED]})
    (line,) = rig.lines()
    assert _QUOTED not in line and "ids_withheld" in line


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_a_field_the_redactor_fails_on_as_text_is_withheld_alone(
    rig: _Rig, text: bool
) -> None:
    """A redactor that reads one field's structure raises when it is handed that field's text."""

    def redact(part: dict[str, Any]) -> dict[str, Any]:
        if "user" in part:
            part["user"] = {**part["user"], "email": "[scrubbed]"}
        return part

    rig.configure(text=text, redact=redact)
    rig.log.warning("signup", extra={"user": {"email": _QUOTED}, "ids": [7, 8]})
    (line,) = rig.lines()
    assert _QUOTED not in line and "signup" in line and "[7, 8]" in line
    assert "[withheld: the redactor failed on this field as written: TypeError]" in line


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
@pytest.mark.parametrize("fails_on", ["message", "field"])
def test_a_line_the_redactor_fails_on_is_written_without_its_content(
    rig: _Rig, fails_on: str, text: bool
) -> None:
    def redact(part: dict[str, Any]) -> Any:
        if fails_on in part and fails_on == "message":
            raise ValueError(_QUOTED)
        return None if fails_on in part else part

    rig.configure(text=text, redact=redact)
    rig.log.warning("token %s", _QUOTED, extra={"field": _QUOTED})
    (line,) = rig.lines()
    assert _QUOTED not in line
    assert "[REDACTED: the redactor failed on this line]" in line
    why = "ValueError" if fails_on == "message" else "returned NoneType, not a mapping"
    assert why in line


# ── a record that cannot be written ──


def _unwritable() -> None:
    """A message whose arguments do not fit it, handed to the module's own handler."""
    record = logging.makeLogRecord(
        {
            "name": "contract.unwritable",
            "msg": "validation failed",
            "args": ([{"input": _QUOTED}],),
            "pathname": "refused.py",
            "lineno": 12,
        }
    )
    logging.getLogger().handlers[0].handle(record)


@pytest.mark.parametrize("redact", [None, _scrub], ids=["no redactor", "redactor"])
def test_a_record_that_cannot_be_written_is_reported_without_its_content(
    rig: _Rig, capsys: pytest.CaptureFixture[str], redact: Any
) -> None:
    """The standard library's report prints the arguments, and the usual one that does not fit is
    what must not be printed: `log.error("validation failed", err.errors())`."""
    rig.configure(redact=redact)
    _unwritable()
    report = capsys.readouterr().err
    assert "contract.unwritable at refused.py:12: TypeError" in report
    assert _QUOTED not in report


class _Stderr:
    """A stderr whose every write raises."""

    def __init__(self, error: type[Exception]) -> None:
        self.error = error

    def write(self, _text: str) -> int:
        raise self.error


def test_a_stderr_that_is_gone_never_raises_out_of_the_log_call(rig: _Rig) -> None:
    rig.configure(redact=_scrub)
    for gone in (_Stderr(BrokenPipeError), None):
        rig.monkeypatch.setattr(sys, "stderr", gone)
        _unwritable()


def test_a_recursion_error_is_never_swallowed(rig: _Rig) -> None:
    rig.configure(redact=_scrub)
    rig.monkeypatch.setattr(sys, "stderr", _Stderr(RecursionError))
    with pytest.raises(RecursionError):
        _unwritable()


# ── levels ──


@pytest.mark.parametrize(
    ("level", "expected"),
    [("debug", 10), (" 35 ", 35), (40, 40), ("no such level", 20), (None, 30)],
)
def test_the_root_level_is_a_name_or_a_number_else_the_environments(
    rig: _Rig, level: str | int | None, expected: int
) -> None:
    rig.monkeypatch.setenv("LOG_LEVEL", "warning")
    rig.configure(level=level)
    assert logging.getLogger().level == expected


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ('{"luxarch.logging_writer_contract.one": "ERROR"}', 40),
        ('{"luxarch.logging_writer_contract.one": true}', 10),
        ('["luxarch.logging_writer_contract.one"]', 10),
        ("not json", 10),
        ("", 10),
    ],
)
def test_the_environments_module_levels_are_over_the_codes_and_a_malformed_one_is_skipped(
    rig: _Rig, given: str, expected: int
) -> None:
    rig.monkeypatch.setenv("LOG_MODULE_LEVELS", given)
    rig.configure(levels={"luxarch.logging_writer_contract.one": "DEBUG"})
    assert logging.getLogger("luxarch.logging_writer_contract.one").level == expected


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_a_stack_is_written(rig: _Rig, text: bool) -> None:
    rig.configure(text=text)
    rig.log.warning("here", stack_info=True)
    assert "test_a_stack_is_written" in rig.lines()[0].partition("Stack (")[2]


def test_exc_info_outside_an_except_block_costs_nothing(rig: _Rig) -> None:
    rig.configure()
    empty = {"msg": "nothing raised", "exc_info": (None, None, None)}
    rig.probe.records.append(logging.makeLogRecord(empty))
    (line,) = rig.json_lines()
    assert line["message"] == "nothing raised" and "exception_type" not in line


def test_the_environment_is_on_every_line(rig: _Rig) -> None:
    rig.configure(environment="staging")
    rig.log.warning("where")
    assert rig.json_lines()[0]["environment"] == "staging"


def test_a_field_may_have_any_name(rig: _Rig) -> None:
    """A name the record uses itself, and the name the module would keep it under."""
    rig.configure()
    rig.log.warning(
        "fields",
        extra={"name": "n", "extra_name": "m", "message": "k", "trace_id": "t"},
    )
    (line,) = rig.json_lines()
    assert line["message"] == "fields" and line["trace_id"] == "t"
    assert line["attributes"] == {"name": "n", "extra_name": "m", "message": "k"}


def test_what_json_cannot_hold_costs_the_value_never_the_line(rig: _Rig) -> None:
    rig.configure()
    cycle: list[object] = []
    cycle.append(cycle)
    rig.log.warning(
        "odd",
        extra={"nan": float("nan"), "half": 0.5, "cycle": cycle, "bad": _Unprintable()},
    )
    rig.log.warning("odd context", extra={"trace_id": float("inf")})
    odd, no_attributes = rig.json_lines()
    assert odd["attributes"]["nan"] == "nan" and odd["attributes"]["half"] == 0.5
    assert odd["attributes"]["cycle"] == "[[...]]"
    assert "_Unprintable object at" in odd["attributes"]["bad"]
    assert no_attributes["trace_id"] == "inf"


# ── text that quotes what was sent ──

# pydantic's own wording of an error, and of a serializer's warning, as text.
_WORDED = {
    "a fixed message": (
        "n\n  Input should be a valid integer [type=int_parsing, "
        f"input_value='{_QUOTED}', input_type=str]\n    For further information",
        "Input should be a valid integer [type=int_parsing, input_value=[withheld]",
    ),
    "a validator's message": (
        f"p\n  Value error, {_QUOTED} is weak [type=value_error, "
        f"input_value='{_QUOTED}', input_type=str]\n    For further information",
        "[withheld] [type=value_error, input_value=[withheld], input_type=str]",
    ),
    "a serializer warning": (
        "Expected `int` [field_name='n', "
        f"input_value='{_QUOTED}, input_type=', input_type=str])\n  return x",
        "[field_name='n', input_value=[withheld], input_type=str])",
    ),
}


@pytest.mark.parametrize("which", list(_WORDED))
@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_the_input_in_pydantics_own_wording_is_cut_from_any_text(
    rig: _Rig, which: str, text: bool
) -> None:
    rig.configure(text=text)
    said, kept = _WORDED[which]
    rig.log.warning(said, extra={"why": said, "all": [said]})
    rig.log.warning("input_value= alone")
    line, plain = rig.lines()
    assert _QUOTED not in line and line.count(kept) == 3
    assert "input_value= alone" in plain


_COOKIE = "session=quoted-from-the-server"


class _ApiError(Exception):
    """An OpenAPI-generated client's error: its message quotes the response."""

    def __init__(self, status: object) -> None:
        super().__init__()
        self.status = status

    def __str__(self) -> str:
        return (
            f"({self.status})\nReason: down\nHTTP response headers: "
            f"{{'Set-Cookie': '{_COOKIE}'}}\nHTTP response body: {_COOKIE}\n"
        )


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_a_response_error_is_withheld_keeping_its_status(rig: _Rig, text: bool) -> None:
    rig.configure(text=text)
    error = _ApiError(503)
    rig.log.warning("failed: %s", error, extra={"why": [error]})
    try:
        raise RuntimeError("wrapped") from error
    except RuntimeError:
        rig.log.exception("failed")
    for line in rig.lines():
        assert _COOKIE not in line
    first, second = rig.lines()
    assert "<_ApiError (HTTP 503): input withheld>" in first
    assert "RuntimeError (HTTP 503) (message withheld" in second


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_text_that_already_holds_a_response_is_written_up_to_it(
    rig: _Rig, text: bool
) -> None:
    rig.configure(text=text)
    said = str(_ApiError("no status"))
    built = f"failed: {said}"
    rig.log.warning(built, extra={"why": said, "kept": "beside"})
    try:
        raise ValueError(said)
    except ValueError:
        rig.log.exception("failed")
    for line in rig.lines():
        assert _COOKIE not in line
    first, second = rig.lines()
    assert "failed: (no status)" in first and "beside" in first
    assert "[server response withheld]" in first
    assert "ValueError (message withheld" in second


# ── header values ──

_SECRETS = ("Set-Cookie", "COOKIE", "authorization", "Proxy-Authorization", "X-Api-Key")


class _Unreadable(dict[str, str]):
    """A headers object that raises when it is read."""

    def __iter__(self) -> Iterator[str]:
        raise RuntimeError(_QUOTED)

    def items(self) -> Any:
        raise RuntimeError(_QUOTED)


def _deep(value: object) -> object:
    for _ in range(40):
        value = [value]
    return value


@pytest.mark.parametrize("fmt", ["json", "text"])
def test_a_secret_header_keeps_its_name_and_never_its_value(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fmt: str
) -> None:
    monkeypatch.setenv("LOG_FORMAT", fmt)
    _configure()
    log = logging.getLogger("luxarch.logging_writer_contract.headers")
    headers = dict.fromkeys(_SECRETS, _QUOTED) | {"Accept": "kept/kept"}
    wire = [(name.encode(), _QUOTED.encode()) for name in _SECRETS]
    log.warning("as the one argument %s", headers)
    log.warning("among arguments %s %s", "first", headers)
    log.warning("wire %s", wire)
    log.warning("a view %s", headers.items())
    log.warning("nested %s", ({"scope": {"headers": tuple(wire)}}, 1))
    log.warning(headers)
    log.warning("extra", extra={"sent": [headers], "Authorization": _QUOTED})
    cyclic: list[Any] = [headers]
    cyclic.append(cyclic)
    log.warning("cyclic %s", cyclic)
    out = capsys.readouterr().out
    assert _QUOTED not in out and len(out.splitlines()) == 8
    for name in _SECRETS:
        assert name in out
    assert out.count("kept/kept") == 6 and "[withheld]" in out


@pytest.mark.parametrize("value", ["unreadable", "deep", "wide"])
def test_what_cannot_be_looked_through_is_withheld(
    capsys: pytest.CaptureFixture[str], value: str
) -> None:
    _configure()
    secret = {"cookie": _QUOTED}
    logged: object = {
        "unreadable": _Unreadable(cookie=_QUOTED),
        "deep": _deep(secret),
        "wide": [secret, [{"n": n} for n in range(30_000)]],
    }[value]
    log = logging.getLogger("luxarch.logging_writer_contract.headers")
    log.warning("got %s %s", logged, 1)
    out = capsys.readouterr().out
    assert _QUOTED not in out and "withheld" in out


def test_a_plain_string_or_a_lone_pair_is_written_as_passed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _configure()
    log = logging.getLogger("luxarch.logging_writer_contract.headers")
    log.warning("%s: %s %s", "authorization", "cookie", ("x-api-key", "required"))
    log.warning("rows %s", [("a", 1), {"cookies": 2}])
    out = capsys.readouterr().out
    assert "withheld" not in out and "required" in out
