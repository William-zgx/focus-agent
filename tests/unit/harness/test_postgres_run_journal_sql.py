from __future__ import annotations

import asyncio
import inspect

from focus_agent.harness.observability.postgres_run_journal import PostgresRunJournal


def test_background_job_insert_value_arity_matches_target_columns():
    source = inspect.getsource(PostgresRunJournal.put)
    statement = source.split("INSERT INTO focus_background_jobs", 1)[1]
    target_columns = [col.strip() for col in statement.split(")", 1)[0].lstrip(" (\n").split(",")]
    values_clause = " ".join(statement.split("VALUES", 1)[1].split("ON CONFLICT", 1)[0].split())
    values = [value.strip() for value in values_clause.strip("() ").split(",")]

    assert len(target_columns) == len(values) == 19
    assert "NULL, NULL, NULL, NULL, NULL" not in values_clause


def test_postgres_count_tool_events_uses_sql_count_query():
    executed: list[tuple[str, tuple[object, ...]]] = []

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=()):
            executed.append((" ".join(sql.split()), params))

        def fetchone(self):
            return {"count": 4}

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

    journal = PostgresRunJournal("postgresql://test")

    async def run_db(operation):
        return operation(FakeConnection())

    journal._run_db = run_db

    assert asyncio.run(journal.count_tool_events("run-1")) == 4
    assert asyncio.run(journal.count_tool_events("run-1", tool_name="search_code")) == 4
    assert executed == [
        ("SELECT COUNT(*) AS count FROM focus_harness_tool_events WHERE run_id = %s", ("run-1",)),
        (
            "SELECT COUNT(*) AS count FROM focus_harness_tool_events "
            "WHERE run_id = %s AND tool_name = %s",
            ("run-1", "search_code"),
        ),
    ]
