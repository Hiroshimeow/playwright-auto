from __future__ import annotations

import asyncio
import copy
from pathlib import Path

from playwright_auto.cdpa_commands import workflow_control_eligibility
from test_cdpa_restart_writer_release import enqueue_restart, successors
from test_cdpa_stop_writer_cleanup import StopActions
from test_stopped_writer_worker_maintenance import configured, evidence, owned, enqueue, execute


def test_verified_maintenance_seals_writer_so_predecessor_stop_successor_launches(configured):
    c = configured
    before_ledger = c.ledger.read_bytes()
    before_hops = copy.deepcopy(c.store.load(c.path)["hops"])
    before_attempts = {
        hop["send_attempt_id"]: c.owner.db.get_command(hop["send_attempt_id"])
        for hop in before_hops
    }
    restart = enqueue_restart(c.worker, c.store.load(c.path), key="restart-waiting-for-maintenance")
    dispatched = execute(c)
    assert dispatched["status"] == "applied", dispatched
    children = successors(c.store, c.state)
    assert len(children) == 1
    successor = children[0]
    assert dispatched["result"]["task_id"] == successor["task_id"]
    assert successor["status"] == "WAITING"
    assert successor["waiting_code"] == "predecessor_stop"
    assert workflow_control_eligibility(successor, "resume")["eligible"] is False
    assert c.owner.get_binding("binding-old")["binding_status"] == "active"

    # Maintenance proves the old page dead and seals its Gate C binding without mutating replaced parent.
    enqueue(c, "maintenance-release-for-restart")
    maintenance = execute(c)
    assert maintenance["status"] == "applied", maintenance
    assert c.owner.get_binding("binding-old")["binding_status"] == "sealed"

    # Next tick on successor finalizes parent STOP_RELEASED and moves successor -> INBOX.
    released_successor = asyncio.run(
        c.worker.advance(
            Path(successor["manifest_path"]),
            c.context,
            scheduling_tasks=c.store.discover(),
        )
    )
    assert released_successor["status"] == "INBOX"
    assert released_successor["waiting_code"] is None
    parent = c.store.load(c.path)
    assert parent["status"] == "STOPPED"
    assert parent["cleanup"]["phase"] == "writer_released"
    assert parent["hops"] == before_hops and c.ledger.read_bytes() == before_ledger
    assert all(c.owner.db.get_command(key) == value for key, value in before_attempts.items())
    assert not c.target.closed and not c.other.closed
    # Duplicate restart replay resolves to the exact created replacement.
    same = enqueue_restart(c.worker, c.state, key=restart["command_id"],
                           version=restart["expected_task_version"])
    assert same["status"] == "applied"
    assert len(successors(c.store, c.state)) == 1
