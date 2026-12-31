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

    status_references = [
        node for node in ast.walk(worker)
        if isinstance(node, ast.Name)
        and node.id == "_record_model_prediction_save_status"
    ]
    assert status_references, "preview worker should retain explicit model save-status writes"

    for status_reference in status_references:
        offload_call = parents.get(status_reference)
        assert isinstance(offload_call, ast.Call)
        assert isinstance(offload_call.func, ast.Attribute)
        assert isinstance(offload_call.func.value, ast.Name)
        assert offload_call.func.value.id == "asyncio"
        assert offload_call.func.attr == "to_thread"
        assert offload_call.args and offload_call.args[0] is status_reference
        assert isinstance(parents.get(offload_call), ast.Await)
