"""The faulthandler crash log is named after the node, like every other log file.

``run.py`` keeps a crash log open for the whole run. This pins that its path comes from
``fault_log_path(node)``, that the helper produces ``logs/fault-<node>.log`` in the same
``<kind>-<node>.log`` shape as ``async_error_log_path(node)``, and that the launcher opens
the fault log through that helper rather than a literal ``fault.log``.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
RUN_PY = REPO / "run.py"


def _log_path_helper(name: str):
    """Load *name* from ``run.py``'s source without importing the launcher's dependency tree."""
    source = RUN_PY.read_text(encoding="utf-8")
    module = ast.parse(source)
    for node in module.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            ns = {"os": os}
            exec(compile(ast.Module(body=[node], type_ignores=[]), str(RUN_PY), "exec"), ns)
            return ns[name]
    raise AssertionError(f"run.py defines no {name}()")


def test_the_fault_log_path_carries_the_node_name():
    fault_log_path = _log_path_helper("fault_log_path")
    assert fault_log_path("Alpha") == os.path.join("logs", "fault-Alpha.log")
    assert fault_log_path("Bravo") == os.path.join("logs", "fault-Bravo.log")


def test_the_fault_log_path_matches_the_async_error_log_shape():
    fault_log_path = _log_path_helper("fault_log_path")
    async_error_log_path = _log_path_helper("async_error_log_path")
    for node in ("Alpha", "Bravo", "node-1"):
        fault = Path(fault_log_path(node))
        errors = Path(async_error_log_path(node))
        assert fault.parent == errors.parent == Path("logs")
        assert fault.name.endswith(f"-{node}.log")
        assert errors.name.endswith(f"-{node}.log")
        assert fault.suffix == errors.suffix == ".log"


def test_run_py_opens_the_fault_log_through_the_helper():
    """A text pin: the launcher's main body builds a whole node stack and cannot run in a test."""
    source = RUN_PY.read_text(encoding="utf-8")
    assert "fault_log_path(args.node)" in source
    assert "'fault.log'" not in source
    assert '"fault.log"' not in source
    assert os.path.join("logs", "fault.log") not in source


def test_faulthandler_still_uses_the_open_fault_log():
    source = RUN_PY.read_text(encoding="utf-8")
    assert "faulthandler.enable(file=fault_log, all_threads=True)" in source
    assert "fault_log.close()" in source
