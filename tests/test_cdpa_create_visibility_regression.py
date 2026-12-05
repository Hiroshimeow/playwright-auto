from __future__ import annotations

import json
from pathlib import Path

from playwright_auto.cdpa_config import load_cdpa_config
from playwright_auto.cdpa_store import TaskStore
from playwright_auto.cdpa_worker import CDPAWorker

from test_cdpa_core import write_config
from test_dashboard_api import request, start_api


def test_create_api_exposes_materializing_task_until_projection_exists(
    tmp_path: Path,
) -> None:
    config, db, server, thread = start_api(tmp_path)
    body = {
        "task": "Create visibility API regression",
        "requested_team": "visibility-api",
        "repository": str(tmp_path),
    }
    headers = {"Idempotency-Key": "create-visibility-api"}
    try:
        status, _response_headers, data = request(
            server, "POST", "/api/tasks", body=body, headers=headers
        )

        assert status == 202
        accepted = json.loads(data)
        assert accepted["status"] == "queued"

        status, response_headers, data = request(
            server, "GET", f"/api/tasks/{accepted['task_id']}"
        )

        assert status == 202
        assert response_headers["Cache-Control"] == "no-store"
        assert json.loads(data) == {
            "task_id": accepted["task_id"],
            "status": "MATERIALIZING",
            "command_id": accepted["command_id"],
            "command_status": "queued",
        }

        replay_status, _replay_headers, replay_data = request(
            server, "POST", "/api/tasks", body=body, headers=headers
        )
        assert replay_status == 202
        assert json.loads(replay_data) == accepted

        store = TaskStore(config)
        worker = CDPAWorker(config, store=store)
        worker.hydrate_runtime()
        applied = worker.dispatch_command_once()

        assert applied is not None
        assert applied["status"] == "applied"
        status, _detail_headers, detail_data = request(
            server, "GET", f"/api/tasks/{accepted['task_id']}"
        )
        assert status == 200
        detail = json.loads(detail_data)
        assert detail["task_id"] == accepted["task_id"]
        created = store.load_task_id(accepted["task_id"])
        assert created is not None
        assert created["applied_command_ids"] == [accepted["command_id"]]
        assert len(
            [state for state in store.discover() if state["task_id"] == accepted["task_id"]]
        ) == 1
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        db.close()


def test_create_api_does_not_hide_applied_projection_invariant_failure(
    tmp_path: Path,
) -> None:
    _config, db, server, thread = start_api(tmp_path)
    body = {
        "task": "Create projection invariant failure",
        "repository": str(tmp_path),
    }
    headers = {"Idempotency-Key": "create-projection-invariant"}
    try:
        status, _response_headers, data = request(
            server, "POST", "/api/tasks", body=body, headers=headers
        )
        assert status == 202
        accepted = json.loads(data)

        db.finish_command(
            accepted["command_id"],
            result={"task_id": accepted["task_id"], "status": "INBOX"},
        )

        status, _headers, data = request(
            server, "GET", f"/api/tasks/{accepted['task_id']}"
        )
        assert status == 503
        error = json.loads(data)["error"]
        assert error["code"] == "task_projection_unavailable"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        db.close()


def test_create_command_is_visible_before_applied_and_replay_is_idempotent(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    store = TaskStore(config)
    worker = CDPAWorker(config, store=store)
    worker.hydrate_runtime()

    command_id = "cmd-create-visibility"
    task_id = "task-create-visibility"
    worker.runtime_db.enqueue_command(
        command_id=command_id,
        idempotency_key="create-visibility",
        kind="create_task",
        task_id=task_id,
        expected_task_version=None,
        payload={
            "task": "Create visibility regression",
            "requested_team": "visibility",
            "repository": str(tmp_path),
            "report_mode": "file",
            "roles": ["PLAN", "REVIEW"],
        },
    )

    original_finish_command = worker.runtime_db.finish_command
    visible_versions: list[int] = []

    def finish_command_guard(
        candidate_command_id: str,
        *,
        result=None,
        error: str | None = None,
    ) -> None:
        if candidate_command_id == command_id and error is None:
            version = worker.runtime_db.get_task_version(task_id)
            detail = worker.runtime_db.get_task_detail(task_id)
            assert version is not None
            assert detail is not None
            assert detail["task_id"] == task_id
            visible_versions.append(version)
        original_finish_command(candidate_command_id, result=result, error=error)

    monkeypatch.setattr(worker.runtime_db, "finish_command", finish_command_guard)

    first = worker._apply_next_command()

    assert first is not None
    assert first["status"] == "applied"
    created = store.load_task_id(task_id)
    assert created is not None
    assert created["applied_command_ids"] == [command_id]
    assert len([state for state in store.discover() if state["task_id"] == task_id]) == 1
    assert worker.runtime_db.get_task_detail(task_id)["task_id"] == task_id
    assert len(visible_versions) == 1

    with worker.runtime_db.connection() as connection:
        connection.execute(
            "UPDATE command_queue SET status = 'queued', started_at = NULL, "
            "finished_at = NULL, result_json = NULL, error = NULL "
            "WHERE command_id = ?",
            (command_id,),
        )

    replay = worker._apply_next_command()

    assert replay is not None
    assert replay["status"] == "applied"
    assert replay["result"]["reconciled"] is True
    replayed = store.load_task_id(task_id)
    assert replayed is not None
    assert replayed["manifest_path"] == created["manifest_path"]
    assert replayed["applied_command_ids"] == [command_id]
    assert len([state for state in store.discover() if state["task_id"] == task_id]) == 1
    assert worker.runtime_db.get_task_detail(task_id)["task_id"] == task_id
    assert len(visible_versions) == 2
