"""Durable Render Workflow entrypoint for official K and prediction history migration."""
from pathlib import Path
import sys

from render import TaskContext, Workflows

# Render Workflow workers may not include the repository root on sys.path.
REPO_ROOT = str(Path(__file__).resolve().parents[1])
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

app = Workflows(default_timeout=86400)


@app.task(name="migrate_official_k_history", timeout_seconds=86400)
def migrate_official_k_history(ctx: TaskContext) -> int:
    # The migration utility is resumable and verifies each date transactionally.
    from scripts.migrate_official_k_history import main

    return main()


@app.task(name="dry_run_official_k_history_migration", timeout_seconds=1800)
def dry_run_official_k_history_migration(ctx: TaskContext) -> int:
    # Connection/schema smoke test only: never inserts or updates target rows.
    from scripts.migrate_official_k_history import main

    return main(["--dry-run"])


@app.task(name="migrate_prediction_history", timeout_seconds=1800)
def migrate_prediction_history(ctx: TaskContext) -> int:
    # Inserts only missing prediction rows; existing rows are never overwritten.
    from scripts.migrate_prediction_history import main

    return main()


@app.task(name="dry_run_prediction_history_migration", timeout_seconds=1800)
def dry_run_prediction_history_migration(ctx: TaskContext) -> int:
    # Compares keys and full row content without modifying the target.
    from scripts.migrate_prediction_history import main

    return main(["--dry-run"])


if __name__ == "__main__":
    app.start()
