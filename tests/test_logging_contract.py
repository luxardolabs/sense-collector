# luxarch:logging-contract asset v8 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit logging-contract`.
"""The logging module's contract, asked of your copy of the module.

Save as `tests/test_logging_contract.py` and set the one EDIT THIS line. `configure_logging(trace_ids=)`
takes a source (the tracing module's `current_trace_ids`) and every record made while a span is current
carries its ids. A module that handles the happy path passes a smoke test; these tests pin what a
smoke test misses, each against a change to the module that would otherwise go unnoticed:

- the ids are the span's pair, under OpenTelemetry's record attribute names, in the order (trace, span);
- the source is called once per record, inside the caller's context, when the record is MADE: a handler
  that formats later (a `MemoryHandler`, a queue) still writes the ids the record was made under;
- a source that raises `Exception` (any subclass) costs the line its ids, never the line; a
  `BaseException` (Ctrl-C) is not swallowed by a log call;
- a source that answers anything but a `(str, str)` tuple costs the line its ids and writes none, and
  nothing is remembered from an earlier good answer;
- a line that carries `extra=` still carries the ids; a caller who names `otelTraceID` / `otelSpanID`
  in `extra=` keeps the caller's and gets none from the span (never one id from each);
- the JSON line has `trace_id` / `span_id` at the top level, once, and the text line names them once;
- configuring again without a source stops writing ids;
- a traceback whose chain (cause, context, exception group) holds a pydantic or FastAPI validation
  error is written without that error's message, in the JSON and the text line, for every logger;
- a validation error passed as a `%s` argument of a log call is written as its type name;
- so is one inside an argument (a list, tuple, set or dict, at any depth), an `extra=` field or a
  `log_context` field; an exception whose arguments or attributes hold one (`detail=err.errors()`)
  is withheld, in a traceback too, and so is an object (a dataclass, a slotted class) holding one;
- an entry of a validation error's `errors()` is written without its `input`, wherever it is passed,
  and an entry whose message is the validator's own (`value_error`, `assertion_error`, a custom type)
  without its `msg` and `ctx` too, each name kept over `[withheld]` and every other key as passed;
- so is an entry with parts left out: one asked for with `include_input=False`, one of pydantic's v1
  API (which has no `input`), one an application cut down or copied into a class; read as a mapping, by
  its views, as the one argument a message names keys of, or spread over a call's own fields; and so is
  what the v1 API holds an error in before `errors()` words it;
- the text of an error the record itself carries (`log.exception(f"failed: {err}")`, asyncio's "never
  retrieved" line) is replaced in the message and the text fields;
- a database driver's error (asyncpg, psycopg, psycopg2, PyMySQL), and SQLAlchemy's wrapper of one
  or of any other driver's, is withheld the same way: its traceback keeps the type, the SQLSTATE and
  the constraint name, and none of the values its message quotes;
- so is every other error SQLAlchemy defines (`PendingRollbackError` repeats the failed flush's
  error), and any error whose message carries `[parameters: ...]` or a PostgreSQL `DETAIL:` line
  (`Key (...)=(...)`, `Failing row contains (...)`), whatever its class (an application's own error
  built from a driver's);
- an argument, field, object or exception that holds no validation error is written as passed;
- a value that raises when it is read is written as its type, and the line is still written.

With `luxarch --emit logging-writer-contract` (what writes a line, its redactor, header values, levels
and the text it cuts), which `--emit logging-contract --update <this file>` writes beside it, these
tests run every line and branch of the module, so your suite needs none of its own for it and its
coverage floor holds on the two alone.

The validation cases raise pydantic's own errors where the repo has pydantic. Without it, they raise a
stand-in that carries pydantic_core's class name and package and gives pydantic's `errors()` entries,
so every case runs in every repo. A validation error from pydantic's v1 API and FastAPI's
`ValidationException` are stand-ins in every repo.

Edit nothing else. A failure here is the module's contract broken, not a test to adapt.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import functools
import gc
import importlib
import json
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager
from types import SimpleNamespace
from typing import Annotated, Any, NamedTuple, Protocol, runtime_checkable

import pytest

# --- EDIT THIS: where your copy of the emitted logging module is imported from. ---
LOGGING_MODULE = "app.core.logging_config"

# The stdlib methods the module replaces; named so the restore reads as what it is.
_MAKE_RECORD = "makeRecord"
_CALL_HANDLERS = "callHandlers"
_TID = "0af7651916cd43dd8448eb211c80319c"
_SID = "b7ad6b7169203331"


class _Probe(logging.Handler):
    """Keeps the records; formatting is the test's to do, when it chooses."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class _Rig:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.module = importlib.import_module(LOGGING_MODULE)
        self.monkeypatch = monkeypatch
        self.log = logging.getLogger("luxarch.logging_contract")
        self.log.setLevel(logging.DEBUG)
        self.probe = _Probe()
        self.log.addHandler(self.probe)
        self.formatter: logging.Formatter | None = None
        self.formatted: list[str] = []

    def configure(
        self, source: Callable[[], Any] | None, text: bool = False, **options: Any
    ) -> None:
        self.monkeypatch.setenv("LOG_FORMAT", "text" if text else "json")
        self.module.configure_logging(
            service="contract", version="1", trace_ids=source, **options
        )
        self.formatter = logging.getLogger().handlers[0].formatter
        assert self.formatter is not None

    def lines(self) -> list[str]:
        assert self.formatter is not None
        return [self.formatter.format(r) for r in self.probe.records]

    def json_lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.lines()]


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Rig]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    make_record = logging.Logger.makeRecord
    call_handlers = logging.Logger.callHandlers
    r = _Rig(monkeypatch)
    try:
        yield r
    finally:
        r.module.configure_logging(service="contract", version="1", trace_ids=None)
        r.log.removeHandler(r.probe)
        root.handlers[:] = handlers
        root.setLevel(level)
        setattr(logging.Logger, _MAKE_RECORD, make_record)
        setattr(logging.Logger, _CALL_HANDLERS, call_handlers)


def _good() -> tuple[str, str]:
    return _TID, _SID


def _has_no_ids(record: logging.LogRecord) -> bool:
    return "otelTraceID" not in record.__dict__ and "otelSpanID" not in record.__dict__


def test_the_record_carries_the_sources_pair_under_otels_names_in_order(
    rig: _Rig,
) -> None:
    rig.configure(_good)
    rig.log.warning("in a span")
    (record,) = rig.probe.records
    assert record.__dict__["otelTraceID"] == _TID
    assert record.__dict__["otelSpanID"] == _SID


def test_the_source_is_called_once_per_record_in_the_callers_context(rig: _Rig) -> None:
    var: contextvars.ContextVar[str] = contextvars.ContextVar("contract_var")
    calls: list[str] = []

    def source() -> tuple[str, str]:
        calls.append(var.get("(context lost)"))
        return _TID, _SID

    rig.configure(source)
    token = var.set("callers-context")
    try:
        rig.log.warning("one")
        rig.log.warning("two")
    finally:
        var.reset(token)
    assert calls == ["callers-context", "callers-context"]


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_a_line_formatted_after_the_span_ends_keeps_the_ids_it_was_made_under(
    rig: _Rig, text: bool
) -> None:
    current: list[tuple[str, str] | None] = [(_TID, _SID)]
    rig.configure(lambda: current[0], text=text)
    rig.log.warning("made inside")
    current[0] = (
        "f" * 32,
        "e" * 16,
    )  # the span ended, another began, before the handler formats
    (line,) = rig.lines()
    assert _TID in line and _SID in line
    assert "f" * 32 not in line and "e" * 16 not in line


_NOT_A_PAIR: list[Any] = [
    None,
    (),
    ("a",),
    ("a", "b", "c"),
    (1, 2),
    ("a", 1),
    (1, "a"),
    "ab",
    {"a": "b"},
    ["a", "b"],
    7,
]


@pytest.mark.parametrize("bad", _NOT_A_PAIR, ids=repr)
def test_an_answer_that_is_not_a_pair_of_strings_writes_no_ids_and_keeps_the_line(
    rig: _Rig, bad: Any
) -> None:
    answers: list[Any] = [_good(), bad]
    rig.configure(lambda: answers.pop(0))
    rig.log.warning("good first")
    rig.log.warning("bad second")
    first, second = rig.probe.records
    assert first.__dict__["otelTraceID"] == _TID
    assert second.getMessage() == "bad second"
    assert _has_no_ids(second)


class _Custom(Exception):
    pass


@pytest.mark.parametrize(
    "error",
    [RuntimeError, ValueError, OSError, ImportError, KeyError, _Custom],
    ids=lambda e: e.__name__,
)
def test_a_source_that_raises_costs_the_line_its_ids_never_the_line(
    rig: _Rig, error: type[Exception]
) -> None:
    answers: list[Any] = [_good(), error("tracing bug")]

    def source() -> Any:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    rig.configure(source)
    rig.log.warning("good first")
    rig.log.warning("raising second")
    first, second = rig.probe.records
    assert first.__dict__["otelTraceID"] == _TID
    assert second.getMessage() == "raising second"
    assert _has_no_ids(second)


@pytest.mark.parametrize(
    "error", [KeyboardInterrupt, SystemExit], ids=lambda e: e.__name__
)
def test_a_base_exception_from_the_source_is_not_swallowed_by_a_log_call(
    rig: _Rig, error: type[BaseException]
) -> None:
    def source() -> tuple[str, str]:
        raise error()

    rig.configure(source)
    with pytest.raises(error):
        rig.log.warning("interrupted")


def test_a_line_carrying_extra_still_carries_the_ids(rig: _Rig) -> None:
    rig.configure(_good)
    rig.log.warning("with fields", extra={"device_id": 7})
    (line,) = rig.json_lines()
    assert line["trace_id"] == _TID and line["span_id"] == _SID
    assert line["attributes"]["device_id"] == 7


def test_the_json_line_has_the_ids_at_the_top_level_once(rig: _Rig) -> None:
    rig.configure(_good)
    rig.log.warning("json")
    (line,) = rig.json_lines()
    assert line["trace_id"] == _TID and line["span_id"] == _SID
    assert "otelTraceID" not in json.dumps(line) and "otelSpanID" not in json.dumps(
        line
    )


def test_the_text_line_names_the_ids_once(rig: _Rig) -> None:
    rig.configure(_good, text=True)
    rig.log.warning("text")
    (line,) = rig.lines()
    assert line.count(f"trace_id={_TID}") == 1 and line.count(f"span_id={_SID}") == 1
    assert "otelTraceID" not in line and "otelSpanID" not in line


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_a_callers_own_otel_id_is_never_paired_with_the_spans_other_id(
    rig: _Rig, text: bool
) -> None:
    rig.configure(_good, text=text)
    rig.log.warning("own trace", extra={"otelTraceID": "CALLER-TID"})
    rig.log.warning("own span", extra={"otelSpanID": "CALLER-SID"})
    own_trace, own_span = rig.lines()
    assert "CALLER-TID" in own_trace and _SID not in own_trace and _TID not in own_trace
    assert "CALLER-SID" in own_span and _TID not in own_span and _SID not in own_span


def test_configuring_again_without_a_source_stops_writing_ids(rig: _Rig) -> None:
    rig.configure(_good)
    rig.configure(None)
    rig.log.warning("no source")
    (record,) = rig.probe.records
    assert _has_no_ids(record)


_QUOTED = "swordfish-for-the-contract"
# How a validation error's text begins: a line without it withholds the error, not only the input that
# the wording's own cut takes out.
_ERRORS_OWN_TEXT = "validation error for"


def _pydantic() -> Any:
    """pydantic and pydantic_core when the repo has them, else None: the stand-in below is used."""
    try:
        return importlib.import_module("pydantic"), importlib.import_module(
            "pydantic_core"
        )
    except ImportError:
        return None


def _stand_in(
    title: str,
    entry: dict[str, object],
    where: tuple[str, str] = ("pydantic_core._pydantic_core", "ValidationError"),
) -> Exception:
    """What these tests raise in a repo without pydantic: a validation error the way pydantic
    builds one, as far as the module reads it. The module knows one by its class's name and package,
    so each is an instance of a class made here with pydantic_core's (`where`), directly over
    `ValueError` as pydantic's is. Its text and repr quote the value it refused, and its `errors()`
    gives pydantic's entries (`type`, `loc`, `msg`, `input`, and `ctx` where pydantic has one). Like
    pydantic's, the instance has no arguments and no attributes of its own: its title and entries
    are its class's, so the module can withhold it only by knowing its class."""
    module, name = where

    def errors(
        self: Exception,
        *,
        include_url: bool = True,
        include_context: bool = True,
        include_input: bool = True,
    ) -> list[dict[str, object]]:
        left_out = {
            "url": not include_url,
            "ctx": not include_context,
            "input": not include_input,
        }
        return [{k: v for k, v in entry.items() if not left_out.get(k)}]

    def text(self: Exception) -> str:
        given = f", input_value={entry['input']!r}" if "input" in entry else ""
        return f"1 validation error for {title}\n  {entry['msg']} [type={entry['type']}{given}]"

    namespace = {
        "__module__": module,
        "errors": errors,
        "__str__": text,
        "__repr__": text,
    }
    refused: Exception = type(name, (ValueError,), namespace)()
    return refused


def _stand_in_refusal() -> Exception:
    message = "Input should be a valid integer, unable to parse string as an integer"
    entry: dict[str, object] = {
        "type": "int_parsing",
        "loc": (),
        "msg": message,
        "input": _QUOTED,
    }
    return _stand_in("int", entry)


def _validation_error() -> Exception:
    found = _pydantic()
    if found is None:
        return _stand_in_refusal()
    pydantic, _ = found
    try:
        pydantic.TypeAdapter(int).validate_python(_QUOTED)
    except pydantic.ValidationError as err:
        refused: Exception = err
        return refused
    raise AssertionError("pydantic accepted the value")


@runtime_checkable
class _Refused(Protocol):
    """A validation error, as far as these tests read one."""

    def errors(self, *, include_input: bool = ...) -> list[dict[str, object]]: ...


def _errors_of(
    err: Exception, *, include_input: bool = True
) -> list[dict[str, object]]:
    assert isinstance(err, _Refused)
    return err.errors(include_input=include_input)


def _stand_in_quoting(kind: str) -> Exception:
    said = f"{_QUOTED!r} is not an address"
    entry: dict[str, object] = {"loc": (), "input": _QUOTED}
    if kind == "assert":
        entry |= {
            "type": "assertion_error",
            "msg": f"Assertion failed, {said}",
            "ctx": {"error": AssertionError(said)},
        }
    elif kind == "custom":
        entry |= {
            "type": "not_an_address",
            "msg": f"{_QUOTED} is not an address",
            "ctx": {"value": _QUOTED},
        }
    else:
        entry |= {
            "type": "value_error",
            "msg": f"Value error, {said}",
            "ctx": {"error": ValueError(said)},
        }
    return _stand_in("function-after[refuse(), str]", entry)


def _quoting(kind: str) -> Exception:
    """A validation error from a validator whose own message quotes the value it refused."""
    found = _pydantic()
    if found is None:
        return _stand_in_quoting(kind)
    pydantic, pydantic_core = found

    def refuse(value: str) -> str:
        if kind == "assert":
            assert value.startswith("@"), f"{value!r} is not an address"
        if kind == "custom":
            raise pydantic_core.PydanticCustomError(
                "not_an_address", "{value} is not an address", {"value": value}
            )
        raise ValueError(f"{value!r} is not an address")

    adapter = pydantic.TypeAdapter(Annotated[str, pydantic.AfterValidator(refuse)])
    try:
        adapter.validate_python(_QUOTED)
    except pydantic.ValidationError as err:
        refused: Exception = err
        return refused
    raise AssertionError("pydantic accepted the value")


class _Refusal(Exception):
    """An HTTP error the way Starlette builds one: the detail is an attribute, not an argument."""

    def __init__(self, status: int, detail: object) -> None:
        super().__init__()
        self.status = status
        self.detail = detail

    def __str__(self) -> str:
        return f"{self.status}: {self.detail}"


@dataclasses.dataclass
class _RowResult:
    row: int
    error: object


class _Slotted:
    __slots__ = ("__error", "row")

    def __init__(self, row: int, error: object) -> None:
        self.row = row
        self.__error = error

    def __repr__(self) -> str:
        return f"_Slotted({self.row}, {self.__error!r})"


def _chained(kind: str) -> BaseException:
    inner = _validation_error()
    if kind == "direct":
        return inner
    if kind == "cause":
        try:
            raise RuntimeError("wrapped") from inner
        except RuntimeError as err:
            return err
    if kind == "context":
        try:
            try:
                raise inner
            except Exception:
                raise RuntimeError("wrapped") from None
        except RuntimeError as err:
            err.__cause__ = None
            err.__suppress_context__ = False
            return err
    return ExceptionGroup("group", [inner])


@pytest.mark.parametrize("kind", ["direct", "cause", "context", "group"])
@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_a_validation_errors_input_never_reaches_a_traceback_line(
    rig: _Rig, kind: str, text: bool
) -> None:
    rig.configure(None, text=text)
    err = _chained(kind)
    try:
        raise err
    except BaseException:
        rig.log.exception("failed")
    (line,) = rig.lines()
    assert _QUOTED not in line
    assert "message withheld" in line


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_a_validation_error_passed_as_a_log_argument_is_written_as_its_type(
    rig: _Rig, text: bool
) -> None:
    rig.configure(None, text=text)
    err = _validation_error()
    rig.log.error("failed: %s", err)
    rig.log.error("failed: %(e)s", {"e": err})
    for line in rig.lines():
        assert _QUOTED not in line
        assert "ValidationError: input withheld" in line


def _raised_with(arg: object) -> BaseException:
    try:
        raise RuntimeError(arg)
    except RuntimeError as err:
        return err


def _in_context(rig: _Rig, err: Exception) -> None:
    bind: Callable[..., AbstractContextManager[None]] = rig.module.log_context
    with bind(error=err):
        rig.log.warning("form_refused")
        # formatted inside the block, as a handler formats a record it is handed
        rig.formatted = rig.lines()


def _traceback_of(rig: _Rig, err: Exception) -> None:
    try:
        raise RuntimeError("import failed", _errors_of(err))
    except RuntimeError:
        rig.log.exception("failed")


def _refusal_traceback(rig: _Rig, err: Exception) -> None:
    errors = _errors_of(err)
    try:
        raise _Refusal(422, errors)
    except _Refusal:
        rig.log.exception("request failed")


def _in_a_cycle(rig: _Rig, err: Exception) -> None:
    holder: list[object] = [err]
    holder.append(holder)
    rig.log.warning("failures: %s", holder)


class _Order:
    """An ORM-style parent: its items refer back to it, and it keeps the errors of its last save."""

    def __init__(self, errors: object) -> None:
        self.items: list[_Item] = []
        self.errors = errors


class _Item:
    def __init__(self, order: _Order) -> None:
        self.order = order
        order.items.append(self)


def _with_a_backref(rig: _Rig, err: Exception) -> None:
    order = _Order(_errors_of(err))
    item = _Item(order)
    rig.log.warning("order %s (%s)", order, item)


def _deep(rig: _Rig, err: Exception) -> None:
    nested: object = err
    for _ in range(20):
        nested = [nested]
    rig.log.warning("failures: %s", nested)


# Each way a caller hands a validation error (or its `errors()`) to a log call, other than the
# traceback and a top-level `%s` argument.
_HANDED: dict[str, Callable[[_Rig, Exception], None]] = {
    "an extra field": lambda r, e: r.log.warning("form_refused", extra={"error": e}),
    "a nested extra field": lambda r, e: r.log.warning(
        "form_refused", extra={"batch": {"rows": [e]}}
    ),
    "a log_context field": _in_context,
    "errors() as an argument": lambda r, e: r.log.warning(
        "form_refused: %s",
        _errors_of(e),
    ),
    "errors() as an extra field": lambda r, e: r.log.warning(
        "form_refused",
        extra={"errors": _errors_of(e)},
    ),
    "one errors() entry": lambda r, e: r.log.warning(
        "form_refused: %s",
        _errors_of(e)[0],
    ),
    "a list argument": lambda r, e: r.log.warning("failures: %s", [e]),
    "a tuple in a dict argument": lambda r, e: r.log.warning(
        "failures: %s", {"batch": [(1, e)]}
    ),
    "a set argument": lambda r, e: r.log.warning("failures: %s", {e}),
    "a mapping argument": lambda r, e: r.log.warning("failures: %(f)s", {"f": [e]}),
    "an exception argument holding it": lambda r, e: r.log.warning(
        "failed: %s", _raised_with(e)
    ),
    "an exception argument holding errors()": lambda r, e: r.log.warning(
        "failed: %s",
        _raised_with(_errors_of(e)),
    ),
    "a traceback whose exception holds errors()": _traceback_of,
    "a list that holds itself": _in_a_cycle,
    "an exception attribute holding errors() as an argument": lambda r, e: (
        r.log.warning("refused: %s", _Refusal(422, _errors_of(e)))
    ),
    "an exception attribute holding errors() as an extra field": lambda r, e: (
        r.log.warning("refused", extra={"error": _Refusal(422, _errors_of(e))})
    ),
    "a traceback whose exception attribute holds errors()": _refusal_traceback,
    "a dataclass argument holding it": lambda r, e: r.log.warning(
        "import finished: %s", [_RowResult(1, e)]
    ),
    "a dataclass extra field holding it": lambda r, e: r.log.warning(
        "row_failed", extra={"result": _RowResult(1, e)}
    ),
    "an object's private slot holding it": lambda r, e: r.log.warning(
        "failed: %s", _Slotted(1, e)
    ),
    "a frozenset argument": lambda r, e: r.log.warning("failed: %s", frozenset({e})),
    "a dict key": lambda r, e: r.log.warning("failed: %s", {e: 1}),
    "errors() of a validator quoting the value": lambda r, e: r.log.warning(
        "refused: %s", _errors_of(_quoting("value"))
    ),
    "errors() of an assert quoting the value": lambda r, e: r.log.warning(
        "refused", extra={"errors": _errors_of(_quoting("assert"))}
    ),
    "errors() of a custom error quoting the value": lambda r, e: r.log.warning(
        "refused: %s", _errors_of(_quoting("custom"))
    ),
    "a list nested twenty deep": _deep,
    "a dict's values view": lambda r, e: r.log.warning(
        "rejected fields: %s", {"age": _errors_of(e)[0]}.values()
    ),
    "a dict's items view as an extra field": lambda r, e: r.log.warning(
        "rejected", extra={"fields": {"age": _errors_of(e)[0]}.items()}
    ),
    "an object and the child that refers back to it": _with_a_backref,
}


@pytest.mark.parametrize("how", list(_HANDED))
@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_a_validation_errors_input_handed_any_other_way_is_withheld(
    rig: _Rig, how: str, text: bool
) -> None:
    rig.configure(None, text=text)
    _HANDED[how](rig, _validation_error())
    (line,) = rig.formatted or rig.lines()
    assert _QUOTED not in line and _ERRORS_OWN_TEXT not in line


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_an_errors_entry_keeps_every_field_but_its_input(rig: _Rig, text: bool) -> None:
    rig.configure(None, text=text)
    err = _validation_error()
    rig.log.warning("refused: %s", _errors_of(err))
    (line,) = rig.lines()
    assert _QUOTED not in line
    assert "int_parsing" in line and "'loc'" in line and "'msg'" in line


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_arguments_and_fields_without_a_validation_error_are_written_as_passed(
    rig: _Rig, text: bool
) -> None:
    rig.configure(None, text=text)
    items = [
        1,
        {"a": (2, "b")},
        {"input": "kept"},
        {"type": "reading", "input": "kept too"},
    ]
    rig.log.warning(
        "n=%s items=%s error=%s",
        3,
        items,
        ValueError("plain text"),
        extra={"device": {"id": 7, "tags": ["x"]}, "input": "also kept"},
    )
    (line,) = rig.lines()
    assert f"n=3 items={items} error=plain text" in line
    if not text:
        attributes = json.loads(line)["attributes"]
        assert attributes == {"device": {"id": 7, "tags": ["x"]}, "input": "also kept"}


@pytest.mark.parametrize("kind", ["value", "assert", "custom"])
def test_an_entry_whose_message_is_the_validators_own_is_written_without_it(
    rig: _Rig, kind: str
) -> None:
    rig.configure(None)
    rig.log.warning("refused: %s", _errors_of(_quoting(kind)))
    (line,) = rig.lines()
    assert _QUOTED not in line
    assert "'loc'" in line and "'type'" in line
    assert "'msg': '[withheld]'" in line and "'ctx': '[withheld]'" in line


def _in_v1(kind: str) -> dict[str, object]:
    """An entry as pydantic's v1 API words one: no `input`, and a dotted type of its own."""
    return {"loc": ("password",), "msg": f"{_QUOTED} is too weak", "type": kind}


# An entry that quotes the value it refused, with some of its parts left out.
_CUT_DOWN: dict[str, Callable[[], dict[str, object]]] = {
    "a validator's, without its input": lambda: _errors_of(
        _quoting("value"), include_input=False
    )[0],
    "an assert's, without its input": lambda: _errors_of(
        _quoting("assert"), include_input=False
    )[0],
    "a custom error's, without its input": lambda: _errors_of(
        _quoting("custom"), include_input=False
    )[0],
    "v1's": lambda: _in_v1("value_error"),
    "v1's, of a class of its own": lambda: _in_v1("value_error.weak_password"),
    "its loc and msg": lambda: {"loc": ["password"], "msg": f"{_QUOTED} is too weak"},
    "its type, loc and ctx": lambda: {
        "type": "value_error",
        "loc": ("password",),
        "ctx": {"error": ValueError(_QUOTED)},
    },
    "its type, loc and input": lambda: {
        "type": "missing",
        "loc": ("password",),
        "input": _QUOTED,
    },
    "an error object for its type": lambda: {
        "type": ValueError(_QUOTED),
        "loc": ("password",),
        "input": _QUOTED,
    },
    "its type and input, of pydantic's own": lambda: {
        "type": "int_parsing",
        "input": _QUOTED,
    },
    "its type and msg, of a validator's own": lambda: {
        "type": "value_error",
        "msg": f"{_QUOTED} is too weak",
    },
    "all but its loc": lambda: {
        "type": "weak_password",
        "msg": f"{_QUOTED} is too weak",
        "input": _QUOTED,
    },
}


@dataclasses.dataclass
class _FieldError:
    """An application's own class for an entry."""

    loc: object
    msg: object
    type: object
    row: int = 7


class _FieldTuple(NamedTuple):
    loc: object
    msg: object


def _with_fields(rig: _Rig, message: str, fields: dict[str, object]) -> None:
    """A warning whose `extra` is a mapping built elsewhere, which an app's own line names field by field."""
    rig.log.handle(
        rig.log.makeRecord(
            rig.log.name,
            logging.WARNING,
            __file__,
            1,
            message,
            (),
            None,
            extra=fields,
        )
    )


# Each way a log call can hold one entry.
_ENTRY_HANDED: dict[str, Callable[[_Rig, dict[str, object]], None]] = {
    "in the list errors() gives": lambda r, e: r.log.warning("refused: %s", [e]),
    "alone": lambda r, e: r.log.warning("refused: %s", e),
    "as a field": lambda r, e: r.log.warning("refused", extra={"errors": [e]}),
    "in an exception's argument": lambda r, e: r.log.warning(
        "refused: %s", _raised_with([e])
    ),
    "by its values": lambda r, e: r.log.warning("refused: %s", e.values()),
    "by its items": lambda r, e: r.log.warning("refused", extra={"why": e.items()}),
    "by the keys the message names": lambda r, e: r.log.warning(
        "refused: %(loc)s %(msg)s %(input)s %(ctx)s",
        {"loc": "", "msg": "", "input": "", "ctx": "", **e},
    ),
    "spread over the call's fields": lambda r, e: _with_fields(r, "refused", e),
    "in a partial's arguments": lambda r, e: r.log.warning(
        "refused: %s", functools.partial(print, [e])
    ),
}


@pytest.mark.parametrize("how", list(_ENTRY_HANDED))
@pytest.mark.parametrize("which", list(_CUT_DOWN))
@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_an_entry_with_parts_left_out_is_withheld_like_a_whole_one(
    rig: _Rig, which: str, how: str, text: bool
) -> None:
    rig.configure(None, text=text)
    _ENTRY_HANDED[how](rig, _CUT_DOWN[which]())
    (line,) = rig.lines()
    assert _QUOTED not in line and "refused" in line


def test_an_entry_with_parts_left_out_keeps_what_quotes_nothing(rig: _Rig) -> None:
    rig.configure(None)
    entry = _in_v1("value_error")
    (whole,) = _errors_of(_validation_error(), include_input=False)
    rig.log.warning("%s", entry)
    rig.log.warning("%s", entry.keys())
    rig.log.warning("%(type)s %(msg)s", entry)
    rig.log.warning("%s", [whole])
    _with_fields(rig, "refused", {**entry, "request": 7})
    _with_fields(rig, "refused", {**whole, "input": _QUOTED})
    lines = rig.json_lines()
    said = "{'loc': ('password',), 'msg': '[withheld]', 'type': 'value_error'}"
    assert lines[0]["message"] == said
    assert lines[1]["message"] == "dict_keys(['loc', 'msg', 'type'])"
    assert lines[2]["message"] == "value_error [withheld]"
    assert lines[3]["message"] == str([whole])
    assert lines[4]["attributes"] == {
        "loc": ["password"],
        "msg": "[withheld]",
        "type": "value_error",
        "request": 7,
    }
    assert lines[5]["attributes"]["msg"] == whole["msg"]
    assert lines[5]["attributes"]["input"] == "[withheld]"


def test_an_entry_copied_into_a_class_keeps_its_other_fields(rig: _Rig) -> None:
    rig.configure(None)
    quoting = f"{_QUOTED} is too weak"
    copied = _FieldError(("password",), quoting, "value_error")
    fixed = _FieldError(("age",), "Field required", "missing")
    rig.log.warning("%s", copied, extra={"errors": [copied]})
    rig.log.warning("%s", _FieldTuple(("password",), quoting))
    rig.log.warning("%s", fixed)
    first, second, third = rig.lines()
    assert _QUOTED not in first and _QUOTED not in second
    kept = "<_FieldError {'loc': ('password',), 'msg': '[withheld]', 'type': "
    assert first.count(f"{kept}'value_error', 'row': 7}}>") == 2
    assert "<_FieldTuple {'loc': ('password',), 'msg': '[withheld]'}>" in second
    assert "msg='Field required'" in third


def test_a_dict_that_is_no_entry_loses_nothing_unsaid(rig: _Rig) -> None:
    """An application's own `loc` and `msg`: what is withheld is named, and the rest is kept."""
    rig.configure(None)
    event = {"loc": "WH-3", "msg": "restock failed", "sku": "A1", "qty": 4}
    rig.log.warning("moved", extra={"event": event})
    (line,) = rig.json_lines()
    assert line["attributes"]["event"] == {**event, "msg": "[withheld]"}


def _finished_task(err: Exception) -> asyncio.Task[None]:
    async def job() -> None:
        raise err

    async def main() -> asyncio.Task[None]:
        task = asyncio.create_task(job())
        await asyncio.wait([task])
        return task

    return asyncio.run(main())


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_a_finished_tasks_error_is_withheld_and_still_reported_by_asyncio(
    rig: _Rig, text: bool
) -> None:
    """Reading the task must not mark its error as retrieved; asyncio's own line about it holds the
    error's text in a string, beside the error."""
    rig.configure(None, text=text)
    asyncios = logging.getLogger("asyncio")
    rig.monkeypatch.setattr(asyncios, "handlers", [rig.probe])
    task = _finished_task(_validation_error())
    rig.log.warning("%s", task, extra={"task": task})
    (read,) = rig.lines()
    assert read.count("<Task: input withheld>") == 2
    del task
    rig.probe.records[0].args = ()
    rig.probe.records[0].__dict__.pop("task")
    rig.probe.records[0].msg = "read"
    gc.collect()
    never = rig.lines()[-1]
    assert "never retrieved" in never and "<ValidationError: input withheld>" in never
    assert _QUOTED not in never


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_an_errors_text_beside_the_error_itself_is_withheld(
    rig: _Rig, text: bool
) -> None:
    rig.configure(None, text=text)
    for err in (_quoting("value"), _wrapped(_driver_error("psycopg")), _unreadable()):
        try:
            raise ExceptionGroup("batch", [err])
        except ExceptionGroup:
            said = "unreadable" if isinstance(err, LookupError) else f"{err} / {err!r}"
            built = f"refused: {said}; kept"
            rig.log.exception(built, extra={"why": said, "n": 1})
    for line in rig.lines():
        assert _QUOTED not in line and "; kept" in line


def _unreadable() -> Exception:
    def closed(self: object) -> str:
        raise LookupError("closed")

    broken = type("Broken", (LookupError,), {"__str__": closed, "__repr__": closed})
    err: Exception = broken(_QUOTED)
    return err


def test_a_place_beside_no_message_is_no_entry(rig: _Rig) -> None:
    rig.configure(None)
    shelf = {"loc": "A7", "type": "shelf", "count": 3}
    rig.log.warning("%s", shelf, extra={"shelves": [shelf]})
    _with_fields(rig, "moved", shelf)
    first, second = rig.json_lines()
    assert first["message"] == str(shelf)
    assert first["attributes"] == {"shelves": [shelf]}
    assert second["attributes"] == shelf


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_what_the_v1_api_holds_an_error_in_is_written_as_its_type(
    rig: _Rig, text: bool
) -> None:
    """`err.raw_errors`: each is a `Representation` over slots, whose repr quotes the error."""

    def shown(self: object) -> str:
        return f"ErrorWrapper(exc=ValueError('{_QUOTED}'), loc=('password',))"

    wrapper = type(
        "ErrorWrapper",
        (),
        {"__module__": "pydantic.v1.error_wrappers", "__repr__": shown},
    )()
    rig.configure(None, text=text)
    rig.log.warning("refused: %s", [wrapper], extra={"raw": wrapper})
    (line,) = rig.lines()
    assert _QUOTED not in line
    assert line.count("<ErrorWrapper: input withheld>") == 2


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_objects_and_exceptions_without_a_validation_error_are_written_as_passed(
    rig: _Rig, text: bool
) -> None:
    rig.configure(None, text=text)
    rig.log.warning(
        "%s %s %s",
        _RowResult(2, "ok"),
        _Refusal(404, "no such page"),
        _Slotted(3, None),
    )
    (line,) = rig.lines()
    assert "_RowResult(row=2, error='ok') 404: no such page _Slotted(3, None)" in line


class _Linked:
    """A live client object whose graph points back at itself (a response and its request, a pool
    and its connections): nothing in it is a validation error."""

    def __init__(self) -> None:
        self.peer = self
        self.parts = [self, {"owner": self}]


class _ClientError(Exception):
    """An HTTP or database client error carrying its live response and whatever state it keeps."""

    def __init__(self, text: str, state: object = None) -> None:
        super().__init__(text)
        self.response = _Linked()
        self.state = state


class _Device:
    def __init__(self, n: int) -> None:
        self.n = n


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_an_ordinary_error_whose_graph_has_a_cycle_keeps_its_text(
    rig: _Rig, text: bool
) -> None:
    rig.configure(None, text=text)
    rig.log.error("HTTP error: %s", _ClientError("503 for /api/devices"))
    err = _ClientError("write failed: field type conflict")
    try:
        raise err
    except _ClientError:
        rig.log.exception("InfluxDB write failed")
    first, second = rig.lines()
    assert "503 for /api/devices" in first and "withheld" not in first
    assert "field type conflict" in second and "withheld" not in second


def test_an_ordinary_error_past_the_walks_reach_keeps_its_text(rig: _Rig) -> None:
    """Past the node budget or the depth bound the walk has found nothing: the value is written."""
    rig.configure(None)
    wide = _ClientError("too many devices", [_Device(n) for n in range(12_000)])
    nested: object = _Device(0)
    for _ in range(24):
        nested = [nested, _Device(1)]
    deep = _ClientError("nested state", nested)
    rig.log.error("failed: %s / %s", wide, deep)
    (line,) = rig.lines()
    assert "too many devices" in line and "nested state" in line
    assert "withheld" not in line


def test_a_validation_error_past_the_walks_reach_is_still_withheld(rig: _Rig) -> None:
    rig.configure(None)
    err = _validation_error()
    entries = [dict(e) for _ in range(10_500) for e in _errors_of(err)]
    wrapped = [_Device(n) for n in range(11_000)] + [_RowResult(1, err)]
    rig.log.warning("refused: %s", entries)
    rig.log.warning("rows: %s", wrapped)
    for line in rig.lines():
        assert _QUOTED not in line


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_values_beside_a_validation_error_are_written_as_passed(
    rig: _Rig, text: bool
) -> None:
    """The walk runs only for an argument that holds a validation error; there, everything else in
    it is written as passed."""
    rig.configure(None, text=text)
    items = [
        1,
        {"a": (2, "b")},
        {"input": "kept"},
        {"type": "reading", "input": "kept too"},
    ]
    batch = [
        items,
        ValueError("plain text"),
        _RowResult(2, "ok"),
        _Refusal(404, "no such page"),
        _Slotted(3, None),
        _validation_error(),
    ]
    rig.log.warning("batch: %s", batch)
    (line,) = rig.lines()
    assert _QUOTED not in line
    message = line if text else json.loads(line)["message"]
    kept = f"[{items!r}, ValueError('plain text'), _RowResult(row=2, error='ok'), "
    assert f"batch: {kept}" in message, message
    assert (
        "_Refusal(), _Slotted(3, None), '<ValidationError: input withheld>']" in message
    )


def test_a_validation_error_beside_a_large_batch_is_withheld(rig: _Rig) -> None:
    """The search of a call stops at its budget; a batch past it never clears the call."""
    rig.configure(None)
    errors = _errors_of(_validation_error())
    rows = [{"device": n, "reading": float(n)} for n in range(60_000)]
    rig.log.warning("rejected", extra={"errors": errors, "batch": rows})
    rig.log.warning("rejected %s of %s", errors, rows)
    for line in rig.lines():
        assert _QUOTED not in line


def test_two_dict_views_in_one_call_are_each_read(rig: _Rig) -> None:
    """Each view is read as its own content: a view's items are new tuples every time it is read."""
    rig.configure(None)
    rejected = {"signup": _errors_of(_validation_error())}
    accepted = {"city": "Bern"}
    rig.log.warning("rejected %s; accepted %s", rejected.items(), accepted.items())
    form_b = {"form_b": _errors_of(_validation_error())}
    rig.log.warning("rejected %s / %s", rejected.items(), form_b.items())
    first, second = rig.lines()
    assert _QUOTED not in first and "Bern" in first
    assert _QUOTED not in second and "form_b" in second


@dataclasses.dataclass
class _ImportRow:
    line: int
    error: object = None


class _ImportFailed(Exception):
    """An import error that names its row; the row keeps the error it failed with."""


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_an_error_and_the_row_that_refers_back_to_it_are_both_withheld(
    rig: _Rig, text: bool
) -> None:
    rig.configure(None, text=text)
    row = _ImportRow(7)
    err = _ImportFailed(row, _validation_error())
    row.error = err
    rig.log.warning("import failed: %s; row %s", err, row)
    rig.log.warning("import failed", extra={"error": err, "row": row})
    for line in rig.lines():
        assert _QUOTED not in line and _ERRORS_OWN_TEXT not in line


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_a_client_error_beside_a_validation_error_keeps_its_text(
    rig: _Rig, text: bool
) -> None:
    """Each argument and field is judged on its own: a validation error in one withholds nothing
    in the others."""
    rig.configure(None, text=text)
    errors = _errors_of(_validation_error())
    rig.log.warning(
        "sync failed: %s; local: %s", _ClientError("503 for /api/sync"), errors
    )
    (line,) = rig.lines()
    assert _QUOTED not in line
    assert "503 for /api/sync" in line


def test_a_validation_error_after_a_batch_past_the_search_is_withheld(
    rig: _Rig,
) -> None:
    """A batch that spends the call's search leaves the arguments after it uncleared: each is
    walked, so a validation error after the batch is withheld too."""
    rig.configure(None)
    errors = _errors_of(_validation_error())
    rows = [{"device": n, "reading": float(n)} for n in range(60_000)]
    rig.log.warning("rejected %s then %s", rows, errors)
    rig.log.warning("rejected %s", [*rows, *errors])
    for line in rig.lines():
        assert _QUOTED not in line


# The other classes the module knows as validation errors: pydantic's v1 API, which pydantic 2
# still ships, and FastAPI's base of `RequestValidationError`.
_OTHER_PACKAGES = {
    "pydantic v1": ("pydantic.v1.error_wrappers", "ValidationError"),
    "fastapi": ("fastapi.exceptions", "ValidationException"),
    "jsonschema": ("jsonschema.exceptions", "ValidationError"),
}


@pytest.mark.parametrize("where", list(_OTHER_PACKAGES))
@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_a_validation_error_from_another_package_is_written_as_its_type(
    rig: _Rig, where: str, text: bool
) -> None:
    rig.configure(None, text=text)
    entry: dict[str, object] = {
        "type": "value_error",
        "loc": ("password",),
        "msg": f"{_QUOTED} is too weak",
    }
    if where == "fastapi":
        entry["input"] = _QUOTED  # pydantic v2's entries, as FastAPI hands them on
    err = _stand_in("Signup", entry, _OTHER_PACKAGES[where])
    rig.log.warning("refused: %s", err)
    try:
        raise err
    except ValueError:
        rig.log.exception("signup failed")
    for line in rig.lines():
        assert _QUOTED not in line


# Where each driver's unique-violation class lives, and where it keeps the SQLSTATE and the
# constraint name: the module knows a driver error by its package.
_DRIVER_ERRORS: dict[str, tuple[str, str, str | None, str | None]] = {
    "asyncpg": ("asyncpg.exceptions", "UniqueViolationError", "sqlstate", "own"),
    "psycopg": ("psycopg.errors", "UniqueViolation", "sqlstate", "diag"),
    "psycopg2": ("psycopg2.errors", "UniqueViolation", "pgcode", "diag"),
    "pymysql": ("pymysql.err", "IntegrityError", None, None),
    "another driver, under SQLAlchemy": ("sqlite3", "IntegrityError", None, None),
}


def _driver_error(where: str) -> Exception:
    """A driver's unique violation, made as that driver makes one: its message quotes the key the
    caller sent (PostgreSQL's DETAIL line; SQLite's quotes none, so only SQLAlchemy's wrapper of it
    quotes the parameters), and a PostgreSQL driver's carries the SQLSTATE and the
    constraint name where that driver keeps them."""
    module, name, state, constraint = _DRIVER_ERRORS[where]
    attrs: dict[str, object] = {"__module__": module}
    if state:
        attrs[state] = "23505"
    said = (
        "UNIQUE constraint failed: t.t"  # SQLite's names the column, never the value
        if module == "sqlite3"
        else 'duplicate key value violates unique constraint "uq_contract"\n'
        f"DETAIL:  Key (t)=({_QUOTED}) already exists."
    )
    err: Exception = type(name, (Exception,), attrs)(said)
    if constraint == "own":
        vars(err)["constraint_name"] = "uq_contract"
    elif constraint == "diag":
        vars(err)["diag"] = SimpleNamespace(constraint_name="uq_contract")
    return err


def _wrapped(orig: Exception) -> Exception:
    """SQLAlchemy's `IntegrityError` over `orig`, as SQLAlchemy builds one: its message repeats the
    driver's and the statement's parameters, and `orig` is the driver's error."""
    statement = type("StatementError", (Exception,), {"__module__": "sqlalchemy.exc"})
    dbapi = type("DBAPIError", (statement,), {"__module__": "sqlalchemy.exc"})
    integrity = type("IntegrityError", (dbapi,), {"__module__": "sqlalchemy.exc"})
    err: Exception = integrity(
        f"({type(orig).__module__}.{type(orig).__name__}) {orig}\n"
        f"[SQL: INSERT INTO t VALUES ($1)]\n[parameters: ('{_QUOTED}',)]"
    )
    vars(err)["orig"] = orig
    return err


@pytest.mark.parametrize("where", list(_DRIVER_ERRORS))
@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_a_database_driver_error_is_written_without_the_values_it_quotes(
    rig: _Rig, where: str, text: bool
) -> None:
    rig.configure(None, text=text)
    orig = _driver_error(where)
    try:
        try:
            raise orig
        except Exception as caught:
            raise _wrapped(caught) from caught
    except Exception:
        rig.log.exception("insert failed")
    rig.log.warning("refused: %s", orig, extra={"error": _wrapped(orig)})
    lines = rig.lines()
    assert len(lines) == 2
    for line in lines:
        assert _QUOTED not in line
    assert "IntegrityError" in lines[0]
    if _DRIVER_ERRORS[where][2]:
        assert "SQLSTATE 23505" in lines[0] and "constraint uq_contract" in lines[0]


def _pending_rollback() -> Exception:
    """SQLAlchemy's `PendingRollbackError`, raised at the next use of a session whose flush failed:
    not a statement's wrapper (it derives from `InvalidRequestError`), and raised with no cause, its
    message repeating the failed flush's driver error. Under `hide_parameters=True` the statement's
    parameters are hidden, and the driver's own text still quotes the value."""
    base = type("SQLAlchemyError", (Exception,), {"__module__": "sqlalchemy.exc"})
    invalid = type("InvalidRequestError", (base,), {"__module__": "sqlalchemy.exc"})
    pending = type("PendingRollbackError", (invalid,), {"__module__": "sqlalchemy.exc"})
    err: Exception = pending(
        "This Session's transaction has been rolled back due to a previous exception during flush."
        " Original exception was: (psycopg.errors.InvalidTextRepresentation) invalid input syntax"
        f' for type uuid: "{_QUOTED}"\n[SQL: SELECT 1 WHERE id = %(id)s]\n'
        "[SQL parameters hidden due to hide_parameters=True]"
    )
    return err


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_every_sqlalchemy_error_is_written_without_the_values_it_quotes(
    rig: _Rig, text: bool
) -> None:
    rig.configure(None, text=text)
    try:
        raise _pending_rollback()
    except Exception:
        rig.log.exception("the session was used after a failed flush")
    rig.log.warning("refused: %s", _pending_rollback())
    lines = rig.lines()
    assert len(lines) == 2
    for line in lines:
        assert _QUOTED not in line
    assert "PendingRollbackError" in lines[0]


@pytest.mark.parametrize(
    "quote",
    [
        f"[parameters: ('{_QUOTED}',)]",
        f"DETAIL:  Key (email)=({_QUOTED}) already exists.",
        'new row for relation "users" violates check constraint "ck_age"\n'
        f"DETAIL:  Failing row contains (7, {_QUOTED}, -1).",
    ],
    ids=["parameters", "detail", "failing-row"],
)
@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_an_error_whose_message_carries_a_drivers_quote_is_withheld(
    rig: _Rig, quote: str, text: bool
) -> None:
    """An application's own error, built from a driver's (`raise SignupFailed(str(err))`), is of no
    driver's class: what its message carries is the driver's quote, so it is withheld by that. Every
    DETAIL line the PostgreSQL server sends may quote row values (a check constraint's `Failing row
    contains (...)` as well as a key's), so any message carrying one is withheld."""
    rig.configure(None, text=text)
    own = type("SignupFailed", (Exception,), {"__module__": "app.errors"})
    try:
        raise own(f"signup failed: {quote}")
    except Exception:
        rig.log.exception("signup failed")
    rig.log.warning("refused: %s", own(quote))
    lines = rig.lines()
    assert len(lines) == 2
    for line in lines:
        assert _QUOTED not in line
    assert "SignupFailed" in lines[0]


class _Unreadable(Mapping[str, object]):
    """A mapping whose store is gone (a closed shelf, a detached lazy collection): reading raises."""

    def __getitem__(self, key: str) -> object:
        raise LookupError("store closed")

    def __iter__(self) -> Iterator[str]:
        raise LookupError("store closed")

    def __len__(self) -> int:
        return 1


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_a_value_that_raises_when_read_is_written_as_its_type(
    rig: _Rig, text: bool
) -> None:
    rig.configure(None, text=text)
    rig.log.warning("state: %s", _Unreadable())
    rig.log.warning("%(state)s", _Unreadable())
    for line in rig.lines():
        assert "<_Unreadable: unreadable, withheld>" in line


def test_functions_classes_and_numbers_beside_a_validation_error_are_written_as_passed(
    rig: _Rig,
) -> None:
    rig.configure(None)
    rig.log.warning("refused: %s", [len, int, 2j, _validation_error()])
    message = json.loads(rig.lines()[0])["message"]
    assert _QUOTED not in message
    assert "[<built-in function len>, <class 'int'>, 2j, " in message


class _ManySlots:
    """Slots as a class writes them: a private one, one never set, and the two that hold no value."""

    __slots__ = ("__dict__", "__held", "__weakref__", "unset")

    def __init__(self, held: object) -> None:
        self.__held = held

    def __repr__(self) -> str:
        return f"_ManySlots({self.__held})"


def test_a_validation_error_in_a_private_slot_is_withheld(rig: _Rig) -> None:
    rig.configure(None)
    rig.log.warning("state: %s", _ManySlots(_validation_error()))
    rig.log.warning("state: %s", _ManySlots("kept"))
    held, plain = (line["message"] for line in rig.json_lines())
    assert _QUOTED not in held
    assert plain == "state: _ManySlots(kept)"


@pytest.mark.parametrize("text", [False, True], ids=["json", "text"])
def test_an_error_that_cannot_be_read_is_withheld_and_its_line_is_written(
    rig: _Rig, text: bool
) -> None:
    """One whose `str()` raises, and a driver's whose diagnostics raise (a closed connection's)."""

    def closed(self: object) -> object:
        raise LookupError("connection closed")

    unreadable = type("Unreadable", (Exception,), {"__str__": closed})
    driver = type(
        "UniqueViolation",
        (Exception,),
        {"__module__": "psycopg.errors", "diag": property(closed), "sqlstate": "23505"},
    )
    rig.configure(None, text=text)
    for error in (unreadable(_QUOTED), driver(_QUOTED)):
        try:
            raise error
        except Exception:
            rig.log.exception("failed")
    first, second = rig.lines()
    assert _QUOTED not in first and "Unreadable (message withheld" in first
    assert _QUOTED not in second and "UniqueViolation (SQLSTATE 23505)" in second


def test_a_record_made_elsewhere_with_no_arguments_is_written(rig: _Rig) -> None:
    rig.configure(None)
    made = logging.makeLogRecord({"msg": ["a", 1], "args": None})
    rig.probe.records.append(made)
    assert rig.json_lines()[0]["message"] == "['a', 1]"
