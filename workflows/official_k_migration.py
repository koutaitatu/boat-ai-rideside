"""Durable Render Workflow entrypoint for official K history migration."""
from render import TaskContext, Workflows

app = Workflows(default_timeout=86400)


@app.task(name="migrate_official_k_history", timeout_seconds=86400)
def migrate_official_k_history(ctx: TaskContext) -> int:
    # The migration utility is resumable and verifies each date transactionally.
    from scripts.migrate_official_k_history import main

    return main()


if __name__ == "__main__":
    app.start()
