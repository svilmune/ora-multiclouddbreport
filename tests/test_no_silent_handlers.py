"""Every except around an OCI call in SCOPE follows the handler rule (Global Constraints).

A handler that catches ServiceError, OCI_CALL_ERRORS or Exception must do one of:
  1. call .record(...) as a top-level statement of the handler body (a record inside an
     if/for/with does not count);
  2. consist of nothing but `raise`;
  3. end in sys.exit(...)  (only inside main);
  4. carry `# scan-issue: ignore (<reason>)` on the except line.
"""
import ast
import re
from pathlib import Path

SOURCE = Path(__file__).resolve().parent.parent / "ora-dbxchecker.py"

# Top-level names: function names, or class names meaning every method (nested functions included).
SCOPE = {
    "build_oci_clients", "discover_compartments", "discover_infrastructures",
    "ExadataCollector", "_collect_pdbs_for", "_collect_databases_for",
    "_collect_db_homes_for", "_collect_all",
    "collect_metrics", "collect_costs", "collect_resource_costs", "collect_exascale",
    "_adb_from_oci", "collect_adb", "collect_base_db", "main",
}

CAUGHT = {"ServiceError", "RequestException", "ConnectTimeout", "ClientError", "CircuitBreakerError",
          "OCI_CALL_ERRORS", "Exception", "BaseException"}
MARKER = re.compile(r"#\s*scan-issue: ignore \(.+\)")


def _caught_names(node) -> set[str]:
    if node is None:  # bare `except:`
        return {"Exception"}
    if isinstance(node, ast.Tuple):
        return set().union(*(_caught_names(e) for e in node.elts))
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.Attribute):
        return {node.attr}
    return set()


def _records(handler: ast.ExceptHandler) -> bool:
    return any(
        isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Attribute) and stmt.value.func.attr == "record"
        for stmt in handler.body
    )


def _only_raise(handler: ast.ExceptHandler) -> bool:
    body = handler.body
    return len(body) == 1 and isinstance(body[0], ast.Raise) and body[0].exc is None


def _ends_in_sys_exit(handler: ast.ExceptHandler) -> bool:
    last = handler.body[-1]
    if not (isinstance(last, ast.Expr) and isinstance(last.value, ast.Call)):
        return False
    func = last.value.func
    return (isinstance(func, ast.Attribute) and func.attr == "exit"
            and isinstance(func.value, ast.Name) and func.value.id == "sys")


def _handlers(top: ast.AST):
    """Yield (handler, enclosing function name) for every handler under `top`."""
    stack = [(top, top.name)]
    while stack:
        node, func = stack.pop()
        for child in ast.iter_child_nodes(node):
            name = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else func
            if isinstance(child, ast.ExceptHandler):
                yield child, name
            stack.append((child, name))


def find_offenders(source: str, scope: set[str]) -> tuple[list[str], set[str]]:
    tree = ast.parse(source)
    lines = source.splitlines()
    offenders: list[str] = []
    found: set[str] = set()
    for top in tree.body:
        if not isinstance(top, (ast.FunctionDef, ast.ClassDef)) or top.name not in scope:
            continue
        found.add(top.name)
        for handler, func in _handlers(top):
            if not (_caught_names(handler.type) & CAUGHT):
                continue
            if _records(handler) or _only_raise(handler):
                continue
            if top.name == "main" and _ends_in_sys_exit(handler):
                continue
            if MARKER.search(lines[handler.lineno - 1]):
                continue
            offenders.append(f"{SOURCE.name}:{handler.lineno} in {top.name}.{func}"
                             if func != top.name else f"{SOURCE.name}:{handler.lineno} in {func}")
    return sorted(offenders, key=lambda s: int(s.split(":")[1].split()[0])), found


def test_no_silent_handlers():
    offenders, found = find_offenders(SOURCE.read_text(encoding="utf-8"), SCOPE)
    assert found == SCOPE, f"SCOPE names not found at top level: {sorted(SCOPE - found)}"
    assert not offenders, (
        f"{len(offenders)} handler(s) break the handler rule:\n  " + "\n  ".join(offenders)
    )


def test_checker_accepts_each_allowed_form_and_flags_the_rest():
    src = '''
import sys
def f():
    try: x()
    except OCI_CALL_ERRORS as e:
        issues.record(e, service="s", operation="o", region="r", scope="c")
    try: x()
    except oci.exceptions.ServiceError:
        raise
    try: x()
    except Exception:  # scan-issue: ignore (name lookup)
        pass
    try: x()
    except ValueError:
        pass
    def inner():
        try: x()
        except (ValueError, oci.exceptions.ServiceError):
            pass
    try: x()
    except Exception:
        sys.exit(1)
    try: x()
    except oci.exceptions.RequestException:
        pass
    try: x()
    except Exception as e:
        if e:
            issues.record(e, service="s", operation="o", region="r", scope="c")
def main():
    try: x()
    except Exception:
        sys.exit(1)
'''
    offenders, found = find_offenders(src, {"f", "main"})
    assert found == {"f", "main"}
    assert [o.split(" in ")[1] for o in offenders] == ["f.inner", "f", "f", "f"]
    # inner, sys.exit outside main, RequestException, and the record nested in an `if`
    assert [int(o.split(":")[1].split()[0]) for o in offenders] == [18, 21, 24, 27]
