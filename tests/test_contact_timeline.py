"""Tests for dashboard per-contact mail_stage summary and chronological timeline API."""

import json
import pytest
from fastapi.testclient import TestClient

from sellbird import dashboard
from sellbird.models.prospect import Prospect
from sellbird.state import StateManager


@pytest.mark.asyncio
async def test_prospects_mail_stage_and_timeline(tmp_path, monkeypatch):
    db_path = tmp_path / "dash.db"
    state = StateManager(str(db_path))
    await state.init_db()

    p1 = Prospect(first_name="Alex", last_name="Rivera", email="alex@acme.io",
                  email_status="risky", company="Acme", title="CEO")
    p2 = Prospect(first_name="Sara", last_name="Chen", email="sara@beta.io",
                  email_status="risky", company="Beta", title="CTO")
    pid1 = await state.add_prospect(p1)
    pid2 = await state.add_prospect(p2)

    # p1 has Step 1 sent, Step 2 scheduled, and an inbound reply
    oid1 = await state.add_outbox_item(
        prospect_id=pid1, to_email="alex@acme.io", subject="quick note",
        body="Hi Alex, saw your site.", send_at="2026-12-21T08:00:00",
        status="approved", campaign_id="c1", step=1,
    )
    await state.update_outbox_item(oid1, status="sent", sent_at="2026-12-21T08:05:00")
    await state.add_outbox_item(
        prospect_id=pid1, to_email="alex@acme.io", subject="follow up",
        body="Second note.", send_at="2026-12-24T08:00:00",
        status="approved", campaign_id="c1", step=2,
    )
    async with state._connect() as db:
        await db.execute(
            "INSERT INTO conversations (id, prospect_id, campaign_id, channel, thread_json, intent, stage, status) "
            "VALUES (?, ?, ?, 'email', ?, 'interested', 'engaged', 'open')",
            (
                "conv1", pid1, "c1",
                json.dumps([
                    {"sender": "prospect", "content": "Sounds interesting, let's chat.", "timestamp": "2026-12-21T09:15:00"},
                    {"sender": "sellbird", "content": "Great, does Tuesday work?", "timestamp": "2026-12-21T09:30:00"},
                ]),
            ),
        )
        await db.commit()

    # p2 has Step 1 scheduled only
    await state.add_outbox_item(
        prospect_id=pid2, to_email="sara@beta.io", subject="beta frontend",
        body="Hi Sara.", send_at="2026-12-22T08:00:00",
        status="approved", campaign_id="c1", step=1,
    )

    monkeypatch.setattr(dashboard, "DB_PATH", db_path)

    # Call endpoint functions directly (no loopback socket needed)
    prospects = await dashboard.get_prospects()
    by_id = {r["id"]: r for r in prospects}
    assert by_id[pid1]["mail_stage"] == "replied"
    assert by_id[pid1]["sent_count"] == 1
    assert by_id[pid1]["queued_count"] == 1
    assert by_id[pid1]["reply_count"] == 1
    assert by_id[pid2]["mail_stage"] == "scheduled"
    assert by_id[pid2]["sent_count"] == 0
    assert by_id[pid2]["queued_count"] == 1

    timeline = await dashboard.get_prospect_timeline(pid1)
    assert timeline["prospect"]["id"] == pid1
    types_statuses = [(e["type"], e["status"]) for e in timeline["events"]]
    assert types_statuses == [
        ("outbox", "sent"),
        ("reply", "received"),
        ("outbound_reply", "sent"),
        ("outbox", "approved"),
    ]
    assert timeline["events"][0]["body"] == "Hi Alex, saw your site."
    assert timeline["events"][1]["body"] == "Sounds interesting, let's chat."
