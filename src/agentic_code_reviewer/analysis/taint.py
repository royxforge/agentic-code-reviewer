"""Lightweight static taint analysis (spec: taint engine).

Tracks common sources -> propagation -> sinks within a single file, using the
AST. Scope is deliberately honest: data flow is resolved intra-file and through
same-file function summaries; cross-module flows, reflection, and dynamic
dispatch are *not* claimed. A sink hit is reported only when a tainted value
can be traced to the sink argument through assignments, calls, containers and
string interpolation.

The verifier treats taint hits as *confirmed* evidence (layer ``taint``) but
only when the flow is real: a sanitizer appropriate for the sink clears the
taint, and parameterised SQL execution (separate params with a static query
string) is treated as mitigated.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field

# ----------------------------------------------------------------------
# Sources
# ----------------------------------------------------------------------
GLOBAL_SOURCES = {
    "request", "req", "params", "query_params", "query", "body", "json_body",
    "headers", "cookies", "form", "files", "environ", "os.environ", "argv",
    "sys.argv", "message", "msg", "payload", "event", "record", "user_input",
    "input_data", "user", "username",
}

SENSITIVE_SOURCES = {
    "password", "passwd", "pwd", "api_key", "apikey", "secret", "token",
    "access_token", "refresh_token", "ssn", "credit_card", "authorization",
    "auth_header", "cookie",
}

# Parameter names that are treated as attacker-controlled inside handlers.
SOURCE_PARAM_NAMES = {
    "request", "req", "params", "query", "body", "payload", "event", "message",
    "data", "input_data", "args",
}

# ----------------------------------------------------------------------
# Sinks: kind -> (module, attr) / bare-name predicates
# ----------------------------------------------------------------------
SINK_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("sql", ("db", "execute")),
    ("sql", ("db", "executemany")),
    ("sql", ("db", "raw_sql")),
    ("sql", ("cursor", "execute")),
    ("sql", ("conn", "execute")),
    ("sql", ("session", "execute")),
    ("shell", ("os", "system")),
    ("shell", ("os", "popen")),
    ("shell", ("subprocess", "call")),
    ("shell", ("subprocess", "run")),
    ("shell", ("subprocess", "Popen")),
    ("shell", ("os", "spawn")),
    ("fs", ("os", "remove")),
    ("fs", ("os", "unlink")),
    ("fs", ("os", "rename")),
    ("fs", ("shutil", "copy")),
    ("fs", ("shutil", "move")),
    ("fs", ("shutil", "rmtree")),
    ("fs", ("os", "path", "join")),
    ("http", ("requests", "get")),
    ("http", ("requests", "post")),
    ("http", ("requests", "put")),
    ("http", ("requests", "delete")),
    ("http", ("httpx", "get")),
    ("http", ("httpx", "post")),
    ("http", ("httpx", "put")),
    ("http", ("httpx", "delete")),
    ("http", ("urlopen",)),
    ("deserialize", ("pickle", "loads")),
    ("deserialize", ("yaml", "load")),
    ("deserialize", ("marshal", "loads")),
]

BARE_SINKS: dict[str, set[str]] = {
    "shell": {"eval", "exec", "compile"},
    "fs": {"open"},
    "http": {"redirect"},
}

# Kind-aware sanitizers: a sanitizer only clears taint for the sink kind(s) it
# actually neutralises. ``str.strip``/``str.replace`` are NOT shell/SQL/fs
# sanitizers, and HTML-escaping does not make a value safe for SQL or a shell.
SANITIZERS: dict[str, set[str]] = {
    "int": {"sql", "shell", "fs"},
    "float": {"sql", "shell", "fs"},
    "bool": {"sql", "shell"},
    "shlex.quote": {"shell"},
    "html.escape": {"html"},
    "markupsafe.escape": {"html"},
    "os.path.basename": {"fs"},
    "secure_filename": {"fs"},
    "werkzeug.utils.secure_filename": {"fs"},
    "urllib.parse.quote": {"http"},
    "urllib.parse.quote_plus": {"http"},
    "urllib.parse.urlencode": {"http"},
}

_ALL_KINDS = {"sql", "shell", "fs", "http", "deserialize", "log", "html"}

_SAFE_SQL_ARGS = True  # execute(sql, params) with a separate args tuple is mitigated


@dataclass
class TaintResult:
    sink_kind: str  # sql | shell | fs | html | http | deserialize | log
    source: str
    file_path: str
    line: int
    chain: str


@dataclass
class _Summary:
    # param index -> sink kinds reachable from that parameter
    sink_kinds: dict[int, set[str]] = field(default_factory=dict)
    returns_param: list[bool] = field(default_factory=list)
    param_names: list[str] = field(default_factory=list)


@dataclass
class _Flow:
    """Taint state for a lexical scope."""

    tainted: set[str] = field(default_factory=set)
    sensitive: set[str] = field(default_factory=set)
    # variable name -> sink kinds for which the value has been neutralised
    safe_for: dict[str, set[str]] = field(default_factory=dict)

    def copy(self) -> _Flow:
        return _Flow(
            tainted=set(self.tainted),
            sensitive=set(self.sensitive),
            safe_for={k: set(v) for k, v in self.safe_for.items()},
        )

    def clear_name(self, name: str) -> None:
        self.tainted.discard(name)
        self.sensitive.discard(name)
        self.safe_for.pop(name, None)

    @staticmethod
    def merge(*flows: _Flow) -> _Flow:
        merged = _Flow()
        for flow in flows:
            merged.tainted |= flow.tainted
            merged.sensitive |= flow.sensitive
        # A name is only considered sanitised for a kind when every incoming
        # path agrees it is sanitised for that kind.
        names = {n for f in flows for n in f.safe_for}
        for name in names:
            per_flow = [f.safe_for.get(name, set()) for f in flows]
            if not per_flow:
                continue
            common = set(per_flow[0])
            for kinds in per_flow[1:]:
                common &= kinds
            if common:
                merged.safe_for[name] = common
        return merged

    def replace(self, other: _Flow) -> None:
        self.tainted = other.tainted
        self.sensitive = other.sensitive
        self.safe_for = other.safe_for


def build_cross_file_summaries(module_asts: dict[str, ast.Module]) -> dict[str, _Summary]:
    """Function summaries for every module, keyed by function name.

    Lets taint flow across module boundaries: a changed file calling a helper
    defined elsewhere resolves the helper's summary (does its parameter reach a
    sink? does it return a tainted value?) the same way same-file summaries
    work. First definition wins on name collisions (a deliberate, documented
    heuristic - no import-resolution).
    """
    merged: dict[str, _Summary] = {}
    for module in module_asts.values():
        funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        for node in ast.walk(module):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                funcs.setdefault(node.name, node)
        local = _build_summaries(funcs)
        for name, summary in local.items():
            merged.setdefault(name, summary)
    return merged


def taint_scan(
    path: str,
    source_lines: list[str],
    module: ast.Module,
    cross_file_summaries: dict[str, _Summary] | None = None,
) -> list[TaintResult]:
    """Run taint analysis over one Python file; never raises.

    ``cross_file_summaries`` (from :func:`build_cross_file_summaries`) extends
    the analysis to helpers defined in other modules.
    """
    try:
        return _scan(path, source_lines, module, cross_file_summaries)
    except Exception:  # noqa: BLE001 - taint analysis must never crash a review
        return []


# ----------------------------------------------------------------------
def _scan(
    path: str,
    source_lines: list[str],
    module: ast.Module,
    cross_file_summaries: dict[str, _Summary] | None = None,
) -> list[TaintResult]:
    funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for node in ast.walk(module):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs.setdefault(node.name, node)

    summaries = _build_summaries(funcs)
    # Merge cross-file summaries last so same-file definitions win. The global
    # map is already fully built, so this can never recurse.
    if cross_file_summaries:
        for name, summary in cross_file_summaries.items():
            summaries.setdefault(name, summary)
    results: list[TaintResult] = []
    flow = _Flow()
    for node in module.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            results += _scan_function(path, source_lines, node, funcs, summaries)
        else:
            results += _scan_statement(
                path, source_lines, node, funcs, summaries, flow, None, None
            )
    return results


def _scan_function(
    path: str,
    source_lines: list[str],
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    summaries: dict[str, _Summary],
    inherited: _Flow | None = None,
    return_exprs: list[ast.expr] | None = None,
) -> list[TaintResult]:
    param_names = _positional_params(func)
    is_handler = _is_route_handler(func)
    flow = inherited.copy() if inherited is not None else _Flow()
    all_params = _all_params(func)
    for p in all_params:
        flow.clear_name(p)
    for p in param_names:
        if p in SOURCE_PARAM_NAMES or is_handler:
            flow.tainted.add(p)
        if p.lower() in SENSITIVE_SOURCES:
            flow.tainted.add(p)
            flow.sensitive.add(p)
    for p in all_params:
        if p not in param_names:
            # *args / **kwargs / keyword-only parameters: treat source-like
            # names the same way; harmless for other names.
            if p in SOURCE_PARAM_NAMES:
                flow.tainted.add(p)
            if p.lower() in SENSITIVE_SOURCES:
                flow.tainted.add(p)
                flow.sensitive.add(p)
    return _scan_body(
        path, source_lines, func.body, funcs, summaries, flow, func, return_exprs
    )


def _scan_body(
    path: str,
    source_lines: list[str],
    body: list[ast.stmt],
    funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    summaries: dict[str, _Summary],
    flow: _Flow,
    scope_func: ast.AST | None,
    return_exprs: list[ast.expr] | None = None,
) -> list[TaintResult]:
    results: list[TaintResult] = []
    for stmt in body:
        results += _scan_statement(
            path, source_lines, stmt, funcs, summaries, flow, scope_func, return_exprs
        )
    return results


def _scan_statement(
    path: str,
    source_lines: list[str],
    node: ast.stmt | ast.AST,
    funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    summaries: dict[str, _Summary],
    flow: _Flow,
    scope_func: ast.AST | None,
    return_exprs: list[ast.expr] | None,
) -> list[TaintResult]:
    results: list[TaintResult] = []
    if isinstance(node, ast.Assign):
        results += _scan_expr_calls(path, node.value, flow, summaries)
        targets = list(node.targets)
        results += _apply_assignment(path, targets, node.value, flow, summaries)
    elif isinstance(node, ast.AnnAssign):
        if node.value is not None:
            results += _scan_expr_calls(path, node.value, flow, summaries)
            results += _apply_assignment(path, [node.target], node.value, flow, summaries)
    elif isinstance(node, ast.AugAssign):
        results += _scan_expr_calls(path, node.value, flow, summaries)
        if isinstance(node.target, ast.Name):
            target = node.target.id
            if _expr_tainted(node.value, flow) or target in flow.tainted:
                flow.tainted.add(target)
                flow.safe_for.pop(target, None)
            if _expr_sensitive(node.value, flow):
                flow.sensitive.add(target)
        elif isinstance(node.target, ast.Subscript):
            base = _dotted(node.target.value)
            if base and (_expr_tainted(node.value, flow) or base in flow.tainted):
                flow.tainted.add(base)
    elif isinstance(node, ast.Expr):
        results += _scan_expr_calls(path, node.value, flow, summaries)
    elif isinstance(node, (ast.If, ast.While)):
        results += _scan_expr_calls(path, node.test, flow, summaries)
        body_flow = flow.copy()
        results += _scan_body(
            path, source_lines, node.body, funcs, summaries, body_flow, scope_func, return_exprs
        )
        else_flow = flow.copy()
        results += _scan_body(
            path,
            source_lines,
            getattr(node, "orelse", []),
            funcs,
            summaries,
            else_flow,
            scope_func,
            return_exprs,
        )
        flow.replace(_Flow.merge(body_flow, else_flow))
    elif isinstance(node, (ast.For, ast.AsyncFor)):
        results += _scan_expr_calls(path, node.iter, flow, summaries)
        body_flow = flow.copy()
        if _expr_tainted(node.iter, flow):
            for name in _assign_target_names(node.target):
                body_flow.tainted.add(name)
                body_flow.safe_for.pop(name, None)
                if name.lower() in SENSITIVE_SOURCES:
                    body_flow.sensitive.add(name)
        results += _scan_body(
            path, source_lines, node.body, funcs, summaries, body_flow, scope_func, return_exprs
        )
        else_flow = flow.copy()
        results += _scan_body(
            path, source_lines, node.orelse, funcs, summaries, else_flow, scope_func, return_exprs
        )
        # The loop may execute zero times: join the incoming state as well.
        flow.replace(_Flow.merge(flow, body_flow, else_flow))
    elif isinstance(node, (ast.With, ast.AsyncWith)):
        for item in node.items:
            results += _scan_expr_calls(path, item.context_expr, flow, summaries)
            if item.optional_vars is not None and _expr_tainted(item.context_expr, flow):
                for name in _assign_target_names(item.optional_vars):
                    flow.tainted.add(name)
                    flow.safe_for.pop(name, None)
        results += _scan_body(
            path, source_lines, node.body, funcs, summaries, flow, scope_func, return_exprs
        )
    elif isinstance(node, ast.Try):
        base_flow = flow.copy()
        results += _scan_body(
            path, source_lines, node.body, funcs, summaries, base_flow, scope_func, return_exprs
        )
        results += _scan_body(
            path,
            source_lines,
            node.orelse,
            funcs,
            summaries,
            base_flow,
            scope_func,
            return_exprs,
        )
        merged_flows = [base_flow]
        for handler in node.handlers:
            handler_flow = flow.copy()
            if handler.name and handler.name in flow.tainted:
                handler_flow.tainted.add(handler.name)
            results += _scan_body(
                path,
                source_lines,
                handler.body,
                funcs,
                summaries,
                handler_flow,
                scope_func,
                return_exprs,
            )
            merged_flows.append(handler_flow)
        results += _scan_body(
            path,
            source_lines,
            node.finalbody,
            funcs,
            summaries,
            base_flow,
            scope_func,
            return_exprs,
        )
        flow.replace(_Flow.merge(*merged_flows))
    elif isinstance(node, ast.Match):
        results += _scan_expr_calls(path, node.subject, flow, summaries)
        case_flows: list[_Flow] = [flow.copy()]
        for case in node.cases:
            case_flow = flow.copy()
            results += _scan_body(
                path,
                source_lines,
                case.body,
                funcs,
                summaries,
                case_flow,
                scope_func,
                return_exprs,
            )
            case_flows.append(case_flow)
        flow.replace(_Flow.merge(*case_flows))
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        # Nested function: analyse its body (with closure taint inherited) so
        # sinks inside nested helpers are not silently ignored.
        results += _scan_function(path, source_lines, node, funcs, summaries, inherited=flow)
    elif isinstance(node, ast.ClassDef):
        for child in node.body:
            results += _scan_statement(
                path, source_lines, child, funcs, summaries, flow, scope_func, return_exprs
            )
    elif isinstance(node, ast.Return):
        if node.value is not None:
            if return_exprs is not None:
                return_exprs.append(node.value)
            results += _scan_expr_calls(path, node.value, flow, summaries)
    else:
        # Remaining simple statements (Raise/Assert/Delete/...) may contain
        # expressions: scan their calls too.
        for descendant in ast.iter_child_nodes(node):
            if isinstance(descendant, ast.expr):
                results += _scan_expr_calls(path, descendant, flow, summaries)
    return results


def _apply_assignment(
    path: str,
    targets: list[ast.expr],
    value: ast.expr | None,
    flow: _Flow,
    summaries: dict[str, _Summary],
) -> list[TaintResult]:
    """Update taint state after ``targets = value``."""
    # Results for calls inside the RHS are reported by _scan_expr_calls; here
    # we only propagate taint to the assigned names.
    if value is None:
        return []
    tainted = _expr_tainted(value, flow)
    sensitive_value = _expr_sensitive(value, flow)
    safe_kinds: set[str] = set()
    if tainted:
        safe_kinds = {
            kind for kind in _ALL_KINDS if not _expr_tainted(value, flow, sink_kind=kind)
        }
    names: list[str] = []
    for target in targets:
        if isinstance(target, ast.Attribute):
            dotted = _dotted(target)
            if dotted:
                names.append(dotted)
        elif isinstance(target, ast.Subscript):
            base = _dotted(target.value)
            if base:
                names.append(base)
        else:
            names.extend(_assign_target_names(target))
    for name in names:
        if not tainted and not sensitive_value:
            flow.clear_name(name)
            continue
        if tainted:
            flow.tainted.add(name)
            flow.safe_for.pop(name, None)
            if safe_kinds:
                flow.safe_for[name] = set(safe_kinds)
        if sensitive_value or (name.lower() in SENSITIVE_SOURCES and tainted):
            flow.sensitive.add(name)
    return []


def _scan_expr_calls(
    path: str,
    expr: ast.AST | None,
    flow: _Flow,
    summaries: dict[str, _Summary],
) -> list[TaintResult]:
    """Check every Call node within an expression (including nested calls)."""
    if expr is None:
        return []
    results: list[TaintResult] = []
    if isinstance(expr, ast.Call):
        results += _check_sink(path, expr, flow)
        results += _summary_sink_hits(path, expr, flow, summaries)
        for arg in expr.args:
            results += _scan_expr_calls(path, arg, flow, summaries)
        for kw in expr.keywords:
            results += _scan_expr_calls(path, kw.value, flow, summaries)
        if isinstance(expr.func, ast.Attribute):
            results += _scan_expr_calls(path, expr.func.value, flow, summaries)
        return results
    for child in ast.iter_child_nodes(expr):
        results += _scan_expr_calls(path, child, flow, summaries)
    return results


# ----------------------------------------------------------------------
def _check_sink(path: str, call: ast.Call, flow: _Flow) -> list[TaintResult]:
    name = _call_name(call)
    if not name:
        return []
    results: list[TaintResult] = []
    for kind, target in SINK_RULES:
        if not _matches(name, target):
            continue
        if kind == "sql":
            if _is_parameterized(call) and not _sql_text_tainted(call, flow):
                continue
            if not _args_tainted(call, flow, sink_kind="sql"):
                continue
        elif not _args_tainted(call, flow, sink_kind=kind):
            continue
        results.append(_result(path, kind, call, flow, f"{name}() receives tainted input"))
    for kind, names in BARE_SINKS.items():
        if name in names and _args_tainted(call, flow, sink_kind=kind):
            results.append(_result(path, kind, call, flow, f"{name}() receives tainted input"))
    # sensitive data leaking into logs / exceptions (``logger.info`` etc.)
    if name.split(".")[-1] in {
        "debug", "info", "warning", "error", "exception", "critical", "log",
    }:
        if _call_has_sensitive_taint(call, flow):
            results.append(
                _result(
                    path,
                    "log",
                    call,
                    flow,
                    f"{name}() logs sensitive data",
                    sensitive_only=True,
                )
            )
    return results


def _result(
    path: str,
    kind: str,
    call: ast.Call,
    flow: _Flow,
    chain: str,
    *,
    sensitive_only: bool = False,
) -> TaintResult:
    args = [*call.args, *[kw.value for kw in call.keywords]]
    if sensitive_only:
        names = sorted(_sensitive_names(args, flow))
    else:
        names = sorted(_tainted_names(args, flow, kind))
    return TaintResult(
        sink_kind=kind,
        source=", ".join(names),
        file_path=path,
        line=call.lineno,
        chain=chain,
    )


# ----------------------------------------------------------------------
def _expr_tainted(
    expr: ast.AST | None,
    flow: _Flow,
    sink_kind: str | None = None,
) -> bool:
    if expr is None:
        return False
    if isinstance(expr, ast.Name):
        if expr.id not in flow.tainted:
            return False
        if sink_kind is not None and sink_kind in flow.safe_for.get(expr.id, set()):
            return False
        return True
    if isinstance(expr, ast.Attribute):
        dotted = _dotted(expr)
        if dotted in GLOBAL_SOURCES:
            return True
        return _expr_tainted(expr.value, flow, sink_kind)
    if isinstance(expr, ast.Subscript):
        return _expr_tainted(expr.value, flow, sink_kind) or _expr_tainted(
            expr.slice, flow, sink_kind
        )
    if isinstance(expr, ast.Call):
        name = _call_name(expr)
        if sink_kind is not None and _is_sanitizer(name, sink_kind):
            return False
        receiver_tainted = (
            _expr_tainted(expr.func.value, flow, sink_kind)
            if isinstance(expr.func, ast.Attribute)
            else False
        )
        return receiver_tainted or _call_args_tainted(expr, flow, sink_kind)
    if isinstance(expr, ast.Constant):
        return False
    if isinstance(expr, ast.JoinedStr):
        return any(_expr_tainted(v, flow, sink_kind) for v in expr.values)
    if isinstance(expr, ast.FormattedValue):
        return _expr_tainted(expr.value, flow, sink_kind)
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return any(_expr_tainted(e, flow, sink_kind) for e in expr.elts)
    if isinstance(expr, ast.Dict):
        for key, val in zip(expr.keys, expr.values, strict=False):
            if key is not None and _expr_tainted(key, flow, sink_kind):
                return True
            if _expr_tainted(val, flow, sink_kind):
                return True
        return False
    if isinstance(expr, ast.Lambda):
        # Creating a lambda evaluates only its default expressions, not body.
        return any(
            _expr_tainted(default, flow, sink_kind)
            for default in expr.args.defaults + expr.args.kw_defaults
            if default is not None
        )
    if isinstance(expr, (ast.Yield, ast.YieldFrom)):
        return _expr_tainted(expr.value, flow, sink_kind)
    # UnaryOp, BinOp, BoolOp, Compare, IfExp, Await, Starred, NamedExpr,
    # comprehensions, slices, etc.: taint flows through child expressions.
    return any(_expr_tainted(child, flow, sink_kind) for child in ast.iter_child_nodes(expr))


def _call_args_tainted(
    call: ast.Call, flow: _Flow, sink_kind: str | None = None
) -> bool:
    for arg in call.args:
        if _expr_tainted(arg, flow, sink_kind):
            return True
    for kw in call.keywords:
        if _expr_tainted(kw.value, flow, sink_kind):
            return True
    return False


def _args_tainted(
    call: ast.Call,
    flow: _Flow,
    sink_kind: str | None = None,
) -> bool:
    return _call_args_tainted(call, flow, sink_kind)


def _call_has_sensitive_taint(call: ast.Call, flow: _Flow) -> bool:
    args = [*call.args, *[kw.value for kw in call.keywords]]
    for arg in args:
        if _expr_tainted(arg, flow, sink_kind="log") and _expr_sensitive(arg, flow):
            return True
    return False


def _expr_sensitive(expr: ast.AST | None, flow: _Flow) -> bool:
    if expr is None:
        return False
    if isinstance(expr, ast.Name):
        return expr.id in flow.sensitive or expr.id.lower() in SENSITIVE_SOURCES
    if isinstance(expr, ast.Attribute):
        return (
            expr.attr.lower() in SENSITIVE_SOURCES
            or _expr_sensitive(expr.value, flow)
        )
    if isinstance(expr, ast.Subscript):
        return _expr_sensitive(expr.value, flow)
    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Attribute) and _expr_sensitive(expr.func.value, flow):
            return True
        return any(_expr_sensitive(a, flow) for a in expr.args) or any(
            _expr_sensitive(kw.value, flow) for kw in expr.keywords
        )
    if isinstance(expr, ast.Constant):
        return False
    return any(_expr_sensitive(child, flow) for child in ast.iter_child_nodes(expr))


def _tainted_names(args: list[ast.expr], flow: _Flow, sink_kind: str | None = None) -> list[str]:
    names: list[str] = []
    for arg in args:
        names += _names_in(arg, flow, sink_kind)
    return names


def _sensitive_names(args: list[ast.expr], flow: _Flow) -> list[str]:
    names: list[str] = []
    for arg in args:
        names += _names_in(arg, flow, None, sensitive_only=True)
    return names


def _names_in(
    expr: ast.AST | None,
    flow: _Flow,
    sink_kind: str | None = None,
    *,
    sensitive_only: bool = False,
) -> list[str]:
    if expr is None:
        return []
    out: list[str] = []
    if isinstance(expr, ast.Name):
        if sensitive_only:
            if expr.id in flow.sensitive or expr.id.lower() in SENSITIVE_SOURCES:
                out.append(expr.id)
        elif _expr_tainted(expr, flow, sink_kind):
            out.append(expr.id)
    for child in ast.iter_child_nodes(expr):
        out += _names_in(child, flow, sink_kind, sensitive_only=sensitive_only)
    return out


def _assign_target_names(target: ast.AST) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        out: list[str] = []
        for elt in target.elts:
            out += _assign_target_names(elt)
        return out
    if isinstance(target, ast.Starred):
        return _assign_target_names(target.value)
    if isinstance(target, ast.Attribute):
        dotted = _dotted(target)
        return [dotted] if dotted else []
    if isinstance(target, ast.Subscript):
        base = _dotted(target.value)
        return [base] if base else []
    return []


def _dotted(node: ast.AST | None) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _call_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        parts: list[str] = []
        cur: ast.AST = func
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _is_sanitizer(name: str, sink_kind: str) -> bool:
    if not name:
        return False
    for sanitizer, kinds in SANITIZERS.items():
        if sink_kind not in kinds:
            continue
        if "." in sanitizer:
            # Dotted sanitizers are matched by full name (or as a suffix, so
            # ``import html as h; h.escape(x)``-style aliases still resolve to
            # their known last two components).
            if name == sanitizer or name.endswith("." + sanitizer):
                return True
        elif name == sanitizer:
            return True
    return False


def _matches(name: str, target: tuple[str, ...]) -> bool:
    parts = name.split(".")
    # target like ("os","system") matches "os.system"; bare ("urlopen",) matches "urlopen"
    if len(target) == 1:
        return parts[-1] == target[0]
    if len(target) == 2:
        return len(parts) >= 2 and parts[-2:] == list(target)
    return len(parts) >= 3 and parts[-3:] == list(target)


def _sql_text_tainted(call: ast.Call, flow: _Flow) -> bool:
    """Whether the SQL query text itself (not just bound params) is tainted."""
    if call.args:
        return _expr_tainted(call.args[0], flow, sink_kind="sql")
    for kw in call.keywords:
        if kw.arg in ("params", "parameters", "args"):
            continue
        if _expr_tainted(kw.value, flow, sink_kind="sql"):
            return True
    return False


def _is_parameterized(call: ast.Call) -> bool:
    """execute(sql, params) with params passed separately.

    Only mitigates when the SQL text itself is static; callers must additionally
    verify the query text is not tainted (see ``_sql_text_tainted``).
    """
    if any(kw.arg in ("params", "parameters", "args") for kw in call.keywords):
        return True
    return len(call.args) >= 2


def _is_route_handler(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for decorator in func.decorator_list:
        if isinstance(decorator, ast.Attribute) and decorator.attr.lower() in {
            "get", "post", "put", "delete", "patch", "route",
        }:
            return True
        if (
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and decorator.func.attr.lower() in {"get", "post", "put", "delete", "patch", "route"}
        ):
            return True
    return False


def _positional_params(func: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    return [a.arg for a in func.args.posonlyargs + func.args.args]


def _all_params(func: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    args = func.args
    names = [a.arg for a in args.posonlyargs + args.args + args.kwonlyargs]
    if args.vararg:
        names.append(args.vararg.arg)
    if args.kwarg:
        names.append(args.kwarg.arg)
    return names


# ----------------------------------------------------------------------
# same-file function summaries (cycle-safe)
# ----------------------------------------------------------------------
def _build_summaries(
    funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
) -> dict[str, _Summary]:
    """For each function: which params reach a sink / flow out through return."""
    summaries: dict[str, _Summary] = {}
    for name, func in funcs.items():
        params = _positional_params(func)
        summaries[name] = _Summary(
            returns_param=[False] * len(params), param_names=list(params)
        )
    # Build callee-first (reverse definition order) so a caller's summary sees
    # the complete summaries of every function it calls.
    for name, func in reversed(list(funcs.items())):
        summary = summaries[name]
        params = _positional_params(func)
        for idx, p in enumerate(params):
            flow = _Flow(tainted={p})
            return_exprs: list[ast.expr] = []
            results = _scan_body(
                name, [], func.body, funcs, summaries, flow, func, return_exprs
            )
            kinds = {r.sink_kind for r in results if r.sink_kind != "flow"}
            if kinds:
                summary.sink_kinds[idx] = kinds
            if any(_expr_tainted(expr, flow) for expr in return_exprs):
                summary.returns_param[idx] = True
    return summaries


def _summary_sink_hits(
    path: str,
    call: ast.Call,
    flow: _Flow,
    summaries: dict[str, _Summary],
) -> list[TaintResult]:
    """Sink hits that flow through a same-file/cross-file function call.

    ``run_query(user_input)`` where ``run_query`` routes its first parameter
    into ``db.execute`` reports a real ``sql`` sink at the call site.
    """
    summary = summaries.get(_call_name(call))
    if summary is None:
        return []
    bound: list[tuple[int, ast.expr]] = []
    for idx, arg in enumerate(call.args):
        bound.append((idx, arg))
    for kw in call.keywords:
        if kw.arg is None:
            continue
        if kw.arg in summary.param_names:
            bound.append((summary.param_names.index(kw.arg), kw.value))
    out: list[TaintResult] = []
    for idx, arg in bound:
        kinds = summary.sink_kinds.get(idx)
        if not kinds:
            continue
        for kind in sorted(kinds):
            if not _expr_tainted(arg, flow, sink_kind=kind):
                continue
            src = ", ".join(sorted(_tainted_names([arg], flow, kind)))
            out.append(
                TaintResult(
                    sink_kind=kind,
                    source=src,
                    file_path=path,
                    line=call.lineno,
                    chain=f"{_call_name(call)}() routes tainted input to a sink",
                )
            )
    return out
