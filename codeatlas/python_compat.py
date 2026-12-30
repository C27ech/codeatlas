"""Isolated Python 3.12 compatibility bridge for the CodeAtlas Python frontends.

Python 3.9 (the supported product entrypoint) cannot parse syntax introduced in
3.10--3.12 such as ``match``/``case``, ``except*``, type parameter lists and
``type`` aliases.  When the host interpreter rejects a file with
``SyntaxError``, this module asks a locally installed ``python3.12`` (or newer)
to run *our own* extraction code under that interpreter.  The analysed project
is never imported or executed: the child only receives the source text over
stdin as JSON and runs CodeAtlas modules plus the standard library.

Protocol (internal)
===================

The child is launched as::

    python3.12 -I -B -c <bootstrap> <codeatlas-repository-root>

with ``-I`` (isolated mode: no cwd/user site on ``sys.path``, ignores ``PYTHON*``
environment variables) and ``-B`` (never write bytecode).  This guarantees a
stray ``json.py`` or ``sitecustomize.py`` in an analysed workspace cannot run.
A JSON request is written to stdin and one JSON response to stdout::

    request  = {"mode": "structure"|"syntax"|"program"|"ping", "path": ..., "text": ...}
    response = {"ok": true, "python": "3.12.16", "result": ...}
             | {"ok": false, "error": "..."}

``structure`` returns the exact :func:`codeatlas.python_structure.analyze_file`
mapping produced under 3.12, ``syntax`` returns the enriched mapping from
:func:`codeatlas.python_syntax.analyze_file`, and ``program`` returns the
JSON wire form of the semantic :class:`codeatlas.ir.ProgramModel` from
:func:`codeatlas.frontends.python_frontend.parse`.  The wire converters in this
module rebuild the dataclasses on the Python 3.9 side, so both interpreters see
the same declarations, bodies, imports, branches and operations.

Environment
===========

``CODEATLAS_PYTHON312``
    Explicit path to a Python >= 3.12 executable, or ``off``/``none``/``0`` to
    disable the bridge.  When set it is authoritative (no ``PATH`` fallback).
``CODEATLAS_PYTHON312_TIMEOUT``
    Per-request timeout in seconds (default 30, minimum 0.1).

When no compatible interpreter can be found the public helpers raise
:class:`CompatError` with a message naming the missing interpreter; callers
turn that into an explicit diagnostic rather than pretending the file is empty.
"""
from __future__ import annotations

import atexit
import json
import math
import os
import select
import shutil
import subprocess
import sys
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .ir import (Expr, FieldModel, FunctionModel, Param, ProgramModel, Span, Stmt,
                 Target, TypeModel)

__all__ = [
    "CompatError",
    "available",
    "interpreter",
    "interpreter_version",
    "reset_cache",
    "should_try_compat_for_syntax_error",
    "unavailable_message",
    "structure_info",
    "syntax_bundle",
    "parse_program",
    "program_to_wire",
    "program_from_wire",
    "run_request",
]

_CHILD_ENV = "CODEATLAS_PYTHON_COMPAT_CHILD"
_INTERPRETER_ENV = "CODEATLAS_PYTHON312"
_TIMEOUT_ENV = "CODEATLAS_PYTHON312_TIMEOUT"
_DEFAULT_TIMEOUT = 30.0
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CANDIDATE_NAMES = ("python3.12", "python3.13", "python3.14", "python3")
_DISABLED_VALUES = ("", "0", "off", "false", "none", "no")
_CHILD_ENV_KEEP = (
    "PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "LC_CTYPE",
    "SYSTEMROOT", "WINDIR", "USERPROFILE", "DYLD_LIBRARY_PATH",
    "LD_LIBRARY_PATH", "LIBPATH",
)

_BOOTSTRAP = """\
import json, sys
sys.path.insert(0, sys.argv[1])
from codeatlas import python_compat as _pc
try:
    _request = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    _response = _pc._child_main(_request)
except BaseException as _exc:
    _response = {"ok": False, "error": "%s: %s" % (type(_exc).__name__, _exc)}
sys.stdout.buffer.write(json.dumps(_response, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
sys.stdout.buffer.flush()
"""


_WORKER_BOOTSTRAP = """\
import json, sys
sys.path.insert(0, sys.argv[1])
from codeatlas import python_compat as _pc
for _line in sys.stdin.buffer:
    try:
        _request = json.loads(_line.decode("utf-8"))
        _response = _pc._child_main(_request)
    except BaseException as _exc:
        _response = {"ok": False, "error": "%s: %s" % (type(_exc).__name__, _exc)}
    sys.stdout.buffer.write(json.dumps(_response, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\\n")
    sys.stdout.buffer.flush()
"""

_WORKER: Dict[str, Any] = {"proc": None, "executable": None}


def _stop_worker() -> None:
    proc = _WORKER.get("proc")
    _WORKER.update({"proc": None, "executable": None})
    if proc is not None:
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=1.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


atexit.register(_stop_worker)


def _worker_request(executable: str, payload: bytes, limit: float) -> Optional[Dict[str, Any]]:
    proc = _WORKER.get("proc")
    if proc is not None and (_WORKER.get("executable") != executable or proc.poll() is not None):
        _stop_worker()
        proc = None
    if proc is None:
        try:
            proc = subprocess.Popen(
                [executable, "-I", "-B", "-c", _WORKER_BOOTSTRAP, _REPO_ROOT],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=_child_env(), cwd=_REPO_ROOT,
            )
        except (OSError, ValueError):
            return None
        _WORKER.update({"proc": proc, "executable": executable})
    try:
        proc.stdin.write(payload + b"\n")
        proc.stdin.flush()
    except Exception:
        _stop_worker()
        return None
    ready, _, _ = select.select([proc.stdout], [], [], limit)
    if not ready:
        _stop_worker()
        raise CompatError(
            "Python 3.12+ compatibility interpreter %s timed out after %.1fs"
            % (executable, limit))
    line = proc.stdout.readline()
    if not line:
        err = b""
        try:
            if proc.stderr:
                err = proc.stderr.read() or b""
        except Exception:
            pass
        _stop_worker()
        detail = err.decode("utf-8", "replace").strip()
        if len(detail) > 2000:
            detail = detail[-2000:]
        raise CompatError(
            "Python compatibility worker %s exited unexpectedly%s"
            % (executable, (": " + detail) if detail else ""))
    try:
        response = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        _stop_worker()
        raise CompatError("Python compatibility worker returned unreadable output (%s)" % exc)
    if not isinstance(response, dict):
        _stop_worker()
        raise CompatError("Python compatibility worker returned a non-object response")
    if not response.get("ok"):
        raise CompatError(str(response.get("error") or "Python compatibility worker reported an error"))
    return response


class CompatError(RuntimeError):
    """The Python 3.12 compatibility backend could not answer a request."""


_CACHE: Dict[str, Any] = {"checked": False, "path": None, "version": None}


# ---------------------------------------------------------------------------
# Interpreter discovery
# ---------------------------------------------------------------------------

def reset_cache() -> None:
    """Forget the cached interpreter path (used by tests and after env changes)."""
    _stop_worker()
    _CACHE.update({"checked": False, "path": None, "version": None})


def _is_child() -> bool:
    return os.environ.get(_CHILD_ENV) == "1"


def _candidate_commands() -> List[str]:
    raw = os.environ.get(_INTERPRETER_ENV)
    if raw is not None:
        value = raw.strip()
        if value.lower() in _DISABLED_VALUES:
            return []
        return [value]
    found: List[str] = []
    for name in _CANDIDATE_NAMES:
        path = shutil.which(name)
        if path and path not in found:
            found.append(path)
    return found


def _probe_version(executable: str) -> Optional[Tuple[int, int]]:
    if os.sep in executable and not os.path.exists(executable):
        return None
    try:
        proc = subprocess.run(
            [executable, "-I", "-B", "-c",
             "import sys; print('%d.%d' % sys.version_info[:2])"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=10.0, env=_child_env(),
            cwd=_REPO_ROOT,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    text = proc.stdout.decode("ascii", "replace").strip()
    parts = text.split(".")
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        return None
    return int(parts[0]), int(parts[1])


def _resolve() -> Optional[str]:
    if _CACHE.get("checked"):
        return _CACHE.get("path")
    path: Optional[str] = None
    version: Optional[Tuple[int, int]] = None
    for candidate in _candidate_commands():
        candidate_version = _probe_version(candidate)
        if candidate_version is not None and candidate_version >= (3, 12):
            path = candidate
            version = candidate_version
            break
    _CACHE.update({"checked": True, "path": path, "version": version})
    return path


def interpreter() -> Optional[str]:
    """Return the resolved Python >= 3.12 executable, or ``None``."""
    return _resolve()


def interpreter_version() -> Optional[Tuple[int, int]]:
    """Return the resolved interpreter's ``(major, minor)``, or ``None``."""
    _resolve()
    return _CACHE.get("version")


def available() -> bool:
    """True when a Python >= 3.12 compatibility interpreter can be launched."""
    return interpreter() is not None


def should_try_compat_for_syntax_error() -> bool:
    """Whether a host ``SyntaxError`` should be retried through the bridge.

    The host must be older than 3.12 and the call must not already be running
    inside a compatibility child (which would otherwise recurse forever).
    """
    return sys.version_info[:2] < (3, 12) and not _is_child()


def unavailable_message() -> str:
    """A stable, actionable explanation for a missing 3.12 interpreter."""
    raw = os.environ.get(_INTERPRETER_ENV)
    if raw is not None and raw.strip() and raw.strip().lower() not in _DISABLED_VALUES:
        tried = raw.strip()
    elif raw is not None and raw.strip().lower() in _DISABLED_VALUES:
        tried = "disabled by %s" % _INTERPRETER_ENV
    else:
        tried = "python3.12 on PATH (also tried python3.13/python3.14/python3)"
    return (
        "Python %d.%d host cannot parse modern Python syntax and no Python >= 3.12 "
        "compatibility interpreter is available (looked for %s). Install python3.12 "
        "or set %s to a Python 3.12+ executable."
        % (sys.version_info[0], sys.version_info[1], tried, _INTERPRETER_ENV)
    )


def _timeout_seconds(timeout: Optional[float]) -> float:
    if timeout is not None:
        value = float(timeout)
        return value if value > 0 else _DEFAULT_TIMEOUT
    raw = os.environ.get(_TIMEOUT_ENV)
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return _DEFAULT_TIMEOUT


def _child_env() -> Dict[str, str]:
    env = {key: os.environ[key] for key in _CHILD_ENV_KEEP if key in os.environ}
    env[_CHILD_ENV] = "1"
    return env


# ---------------------------------------------------------------------------
# Child invocation
# ---------------------------------------------------------------------------

def run_request(request: Dict[str, Any], timeout: Optional[float] = None) -> Dict[str, Any]:
    """Run one request in an isolated Python >= 3.12 child and return the response.

    Raises :class:`CompatError` for a missing interpreter, timeout, non-zero
    exit, malformed child output or an error reported by the child.
    """
    executable = interpreter()
    if not executable:
        raise CompatError(unavailable_message())
    try:
        payload = json.dumps(request, ensure_ascii=True).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise CompatError("compatibility request is not JSON serialisable: %s" % exc)
    limit = _timeout_seconds(timeout)
    worker_response = _worker_request(executable, payload, limit)
    if worker_response is not None:
        return worker_response
    try:
        proc = subprocess.run(
            [executable, "-I", "-B", "-c", _BOOTSTRAP, _REPO_ROOT],
            input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=limit, env=_child_env(), cwd=_REPO_ROOT,
        )
    except subprocess.TimeoutExpired:
        raise CompatError(
            "Python %s compatibility interpreter %s timed out after %.1fs"
            % ("3.12+", executable, limit)
        )
    except OSError as exc:
        raise CompatError(
            "could not start Python compatibility interpreter %s: %s" % (executable, exc)
        )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        if len(detail) > 2000:
            detail = detail[-2000:]
        raise CompatError(
            "Python compatibility child %s exited with code %d%s"
            % (executable, proc.returncode, (": " + detail) if detail else "")
        )
    try:
        response = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        snippet = proc.stdout[:200].decode("utf-8", "replace")
        raise CompatError(
            "Python compatibility child returned unreadable output (%s): %r" % (exc, snippet)
        )
    if not isinstance(response, dict):
        raise CompatError("Python compatibility child returned a non-object response")
    if not response.get("ok"):
        raise CompatError(str(response.get("error") or "Python compatibility child reported an error"))
    return response


def _child_main(request: Any) -> Dict[str, Any]:
    """Entry point executed inside the Python >= 3.12 child process."""
    if not isinstance(request, dict):
        return {"ok": False, "error": "compat request must be a JSON object"}
    if sys.version_info[:2] < (3, 12):
        return {
            "ok": False,
            "error": "compat interpreter is Python %d.%d; need >= 3.12"
                     % (sys.version_info[0], sys.version_info[1]),
        }
    # A 3.12+ child never needs to recurse; protect against accidental nesting.
    os.environ[_CHILD_ENV] = "1"
    mode = str(request.get("mode") or "")
    raw_path = request.get("path")
    path = "" if raw_path is None else str(raw_path)
    raw_text = request.get("text")
    text = "" if raw_text is None else str(raw_text)
    try:
        if mode == "ping":
            result: Any = {"version": "%d.%d.%d" % sys.version_info[:3]}
        elif mode == "structure":
            from . import python_structure
            result = python_structure.analyze_file(path, text)
        elif mode == "syntax":
            from . import python_syntax
            result = python_syntax.analyze_file(path, text)
        elif mode == "program":
            from .frontends import python_frontend
            result = program_to_wire(python_frontend.parse(text, path=path))
        else:
            return {"ok": False, "error": "unknown compatibility mode: %r" % mode}
    except Exception as exc:  # report, never crash with only a traceback
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    return {
        "ok": True,
        "python": "%d.%d.%d" % sys.version_info[:3],
        "result": result,
    }


def _result_of(request: Dict[str, Any], label: str) -> Dict[str, Any]:
    response = run_request(request)
    result = response.get("result")
    if not isinstance(result, dict):
        raise CompatError("Python compatibility child returned no %s data" % label)
    return result


def structure_info(path: str, text: str) -> Dict[str, Any]:
    """Return ``python_structure.analyze_file`` output computed under Python 3.12."""
    return _result_of({"mode": "structure", "path": path, "text": text}, "structure")


def syntax_bundle(path: str, text: str) -> Dict[str, Any]:
    """Return ``python_syntax.analyze_file`` output computed under Python 3.12."""
    result = _result_of({"mode": "syntax", "path": path, "text": text}, "syntax")
    if not isinstance(result.get("operations"), dict):
        raise CompatError("Python compatibility child returned syntax data without operations")
    return result


def parse_program(path: str, text: str) -> ProgramModel:
    """Return the semantic ProgramModel produced by ``python_frontend.parse`` under 3.12."""
    wire = _result_of({"mode": "program", "path": path, "text": text}, "program")
    try:
        return program_from_wire(wire)
    except CompatError:
        raise
    except Exception as exc:
        raise CompatError("invalid ProgramModel wire data from compatibility child: %s" % exc)


# ---------------------------------------------------------------------------
# ProgramModel wire format (JSON-safe, reconstruction on the Python 3.9 side)
# ---------------------------------------------------------------------------

def _json_safe(value: Any) -> Any:
    """Convert an arbitrary value into something ``json.dumps`` accepts."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_json_safe(item) for item in value), key=lambda item: str(item))
    return str(value)


def _optional_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _span_to_wire(span: Span) -> Dict[str, Any]:
    return {
        "start_line": int(span.start_line), "start_col": int(span.start_col),
        "end_line": int(span.end_line), "end_col": int(span.end_col),
        "start_offset": int(span.start_offset), "end_offset": int(span.end_offset),
        "address": span.address, "address_hex": span.address_hex,
        "section": span.section,
    }


def _span_from_wire(data: Any) -> Span:
    if not isinstance(data, dict):
        data = {}

    def _num(key: str, default: int) -> int:
        value = data.get(key, default)
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    address = data.get("address")
    return Span(
        start_line=_num("start_line", 1), start_col=_num("start_col", 1),
        end_line=_num("end_line", 1), end_col=_num("end_col", 1),
        start_offset=_num("start_offset", 0), end_offset=_num("end_offset", 0),
        address=_optional_int(address),
        address_hex=None if data.get("address_hex") is None else str(data.get("address_hex")),
        section=None if data.get("section") is None else str(data.get("section")),
    )


def _expr_to_wire(expr: Optional[Expr]) -> Optional[Dict[str, Any]]:
    if expr is None:
        return None
    return {
        "tag": expr.tag, "span": _span_to_wire(expr.span), "name": expr.name,
        "value": _json_safe(expr.value), "op": expr.op,
        "args": [_expr_to_wire(arg) for arg in expr.args],
        "attr": expr.attr, "func": _expr_to_wire(expr.func),
        "kwargs": [[key, _expr_to_wire(value)] for key, value in expr.kwargs],
        "reason": expr.reason,
    }


def _expr_from_wire(data: Any) -> Optional[Expr]:
    if data is None:
        return None
    if not isinstance(data, dict):
        raise CompatError("invalid Expr wire data")
    return Expr(
        str(data.get("tag") or ""), _span_from_wire(data.get("span")),
        name=data.get("name"), value=data.get("value"), op=data.get("op"),
        args=tuple(_expr_from_wire(arg) for arg in (data.get("args") or [])),
        attr=data.get("attr"), func=_expr_from_wire(data.get("func")),
        kwargs=tuple((str(key), _expr_from_wire(value))
                     for key, value in (data.get("kwargs") or [])),
        reason=data.get("reason"),
    )


def _target_to_wire(target: Optional[Target]) -> Optional[Dict[str, Any]]:
    if target is None:
        return None
    return {
        "kind": target.kind, "span": _span_to_wire(target.span), "name": target.name,
        "base": target.base, "field": target.field, "reason": target.reason,
    }


def _target_from_wire(data: Any) -> Optional[Target]:
    if data is None:
        return None
    if not isinstance(data, dict):
        raise CompatError("invalid Target wire data")
    return Target(
        str(data.get("kind") or ""), _span_from_wire(data.get("span")),
        name=data.get("name"), base=data.get("base"), field=data.get("field"),
        reason=data.get("reason"),
    )


def _stmt_to_wire(stmt: Stmt) -> Dict[str, Any]:
    return {
        "tag": stmt.tag, "span": _span_to_wire(stmt.span),
        "target": _target_to_wire(stmt.target), "value": _expr_to_wire(stmt.value),
        "op": stmt.op, "test": _expr_to_wire(stmt.test),
        "body": [_stmt_to_wire(item) for item in stmt.body],
        "orelse": [_stmt_to_wire(item) for item in stmt.orelse],
        "reason": stmt.reason,
    }


def _stmt_from_wire(data: Any) -> Stmt:
    if not isinstance(data, dict):
        raise CompatError("invalid Stmt wire data")
    return Stmt(
        str(data.get("tag") or ""), _span_from_wire(data.get("span")),
        target=_target_from_wire(data.get("target")),
        value=_expr_from_wire(data.get("value")), op=data.get("op"),
        test=_expr_from_wire(data.get("test")),
        body=[_stmt_from_wire(item) for item in (data.get("body") or [])],
        orelse=[_stmt_from_wire(item) for item in (data.get("orelse") or [])],
        reason=data.get("reason"),
    )


def _param_to_wire(param: Param) -> Dict[str, Any]:
    return {
        "name": param.name, "kind": param.kind, "type_name": param.type_name,
        "annotation": param.annotation, "index": int(param.index),
    }


def _param_from_wire(data: Any) -> Param:
    if not isinstance(data, dict):
        raise CompatError("invalid Param wire data")
    try:
        index = int(data.get("index", 0))
    except (TypeError, ValueError):
        index = 0
    return Param(
        str(data.get("name") or ""), str(data.get("kind") or ""),
        str(data.get("type_name") or ""), str(data.get("annotation") or ""),
        index,
    )


def _field_to_wire(field: FieldModel) -> Dict[str, Any]:
    return {
        "name": field.name, "type_name": field.type_name, "kind": field.kind,
        "span": _span_to_wire(field.span),
    }


def _field_from_wire(data: Any) -> FieldModel:
    if not isinstance(data, dict):
        raise CompatError("invalid FieldModel wire data")
    return FieldModel(
        str(data.get("name") or ""), str(data.get("type_name") or ""),
        str(data.get("kind") or ""), _span_from_wire(data.get("span")),
    )


def _type_to_wire(model: TypeModel) -> Dict[str, Any]:
    return {
        "name": model.name,
        "fields": [_field_to_wire(field) for field in model.fields],
        "span": _span_to_wire(model.span), "language": model.language,
    }


def _type_from_wire(data: Any) -> TypeModel:
    if not isinstance(data, dict):
        raise CompatError("invalid TypeModel wire data")
    return TypeModel(
        str(data.get("name") or ""),
        [_field_from_wire(field) for field in (data.get("fields") or [])],
        _span_from_wire(data.get("span")),
        str(data.get("language") or ""),
    )


def _function_to_wire(function: FunctionModel) -> Dict[str, Any]:
    return {
        "name": function.name,
        "params": [_param_to_wire(param) for param in function.params],
        "return_kind": function.return_kind, "return_type": function.return_type,
        "body": [_stmt_to_wire(stmt) for stmt in function.body],
        "span": _span_to_wire(function.span), "domain": function.domain,
        "language": function.language, "doc": function.doc,
        "preconditions": list(function.preconditions or []),
        "class_name": function.class_name, "parse_error": function.parse_error,
        "assumptions": list(function.assumptions or []),
        "module_path": function.module_path,
    }


def _function_from_wire(data: Any) -> FunctionModel:
    if not isinstance(data, dict):
        raise CompatError("invalid FunctionModel wire data")
    return FunctionModel(
        name=str(data.get("name") or ""),
        params=[_param_from_wire(param) for param in (data.get("params") or [])],
        return_kind=str(data.get("return_kind") or ""),
        return_type=str(data.get("return_type") or ""),
        body=[_stmt_from_wire(stmt) for stmt in (data.get("body") or [])],
        span=_span_from_wire(data.get("span")),
        domain=str(data.get("domain") or ""),
        language=str(data.get("language") or ""),
        doc=str(data.get("doc") or ""),
        preconditions=[str(item) for item in (data.get("preconditions") or [])],
        class_name=data.get("class_name"),
        parse_error=data.get("parse_error"),
        assumptions=[str(item) for item in (data.get("assumptions") or [])],
        module_path=data.get("module_path"),
    )


def program_to_wire(program: ProgramModel) -> Dict[str, Any]:
    """Serialise a ``ProgramModel`` into JSON-safe plain data."""
    return {
        "path": program.path, "language": program.language, "domain": program.domain,
        "functions": {name: _function_to_wire(fn)
                      for name, fn in (program.functions or {}).items()},
        "types": {name: _type_to_wire(model)
                  for name, model in (program.types or {}).items()},
        "assumptions": list(program.assumptions or []),
        "diagnostics": _json_safe(program.diagnostics or []),
        "source_hash": program.source_hash or "",
        "imports": _json_safe(program.imports or []),
        "imported_functions": {name: _function_to_wire(fn)
                               for name, fn in (program.imported_functions or {}).items()},
        "extra": _json_safe(program.extra or {}),
    }


def program_from_wire(data: Any) -> ProgramModel:
    """Rebuild a ``ProgramModel`` from :func:`program_to_wire` output."""
    if not isinstance(data, dict):
        raise CompatError("invalid ProgramModel wire data")
    functions = data.get("functions") or {}
    types = data.get("types") or {}
    imported = data.get("imported_functions") or {}
    if not isinstance(functions, dict) or not isinstance(types, dict) \
            or not isinstance(imported, dict):
        raise CompatError("invalid ProgramModel wire maps")
    extra = data.get("extra") or {}
    return ProgramModel(
        path=str(data.get("path") or ""),
        language=str(data.get("language") or ""),
        domain=str(data.get("domain") or ""),
        functions={str(name): _function_from_wire(item)
                   for name, item in functions.items()},
        types={str(name): _type_from_wire(item) for name, item in types.items()},
        assumptions=[str(item) for item in (data.get("assumptions") or [])],
        diagnostics=[dict(item) if isinstance(item, dict) else item
                     for item in (data.get("diagnostics") or [])],
        source_hash=str(data.get("source_hash") or ""),
        imports=[dict(item) if isinstance(item, dict) else item
                 for item in (data.get("imports") or [])],
        imported_functions={str(name): _function_from_wire(item)
                            for name, item in imported.items()},
        extra=dict(extra) if isinstance(extra, dict) else {},
    )
