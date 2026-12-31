import ast
from pathlib import Path


def test_preview_monitor_status_db_writes_are_offloaded_from_event_loop():
    source = Path("app/main.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    worker = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_preview_monitor_worker"
    )
    parents = {
        child: parent
        for parent in ast.walk(worker)
        for child in ast.iter_child_nodes(parent)
    }
    status_calls = [
        node for node in ast.walk(worker)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_record_model_prediction_save_status"
    ]
    assert status_calls, "preview worker should retain explicit model save-status writes"

    for status_call in status_calls:
        offload_call = parents.get(status_call)
        assert isinstance(offload_call, ast.Call)
        assert isinstance(offload_call.func, ast.Attribute)
        assert isinstance(offload_call.func.value, ast.Name)
        assert offload_call.func.value.id == "asyncio"
        assert offload_call.func.attr == "to_thread"
        assert isinstance(parents.get(offload_call), ast.Await)
