"""Undated programme links must not become confirmed occurrences in plans."""
from datetime import date

import pytest
from sqlalchemy import func, select

from app.discovery import plan_day_problem
from app.models import Activity, Candidate, Participant, Plan
from tests.test_ranking import NOW, idea

UNDATED = ["turbina-programme", "akvarium-programme", "artegalata-clay-coffee"]


@pytest.mark.parametrize("activity_id", UNDATED)
def test_undated_creation_is_rejected_without_orphan_plan(client, activity_id):
    with client.app.state.sessions() as db:
        before = db.scalar(select(func.count()).select_from(Plan))
    response = client.post("/api/plans", json={
        "title": "A real dated plan", "nickname": "Host", "day": "2026-11-28", "activity_id": activity_id,
    })
    assert response.status_code == 422
    assert "confirmed event date" in response.json()["detail"]
    with client.app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Plan)) == before
        assert not list(db.scalars(select(Participant)))
        assert not list(db.scalars(select(Candidate)))


@pytest.mark.parametrize("activity_id", UNDATED)
def test_undated_suggestion_does_not_change_existing_plan(client, plan, activity_id):
    path = f"/api/plans/{plan['id']}"
    response = client.post(path + "/candidates", json={"activity_id": activity_id})
    assert response.status_code == 422
    saved = client.get(path).json()
    assert saved["candidates"] == [] and saved["selected_candidate"] is None
    assert saved["participants"] == ["Alex"]
    assert client.get(f"/api/activities/{activity_id}").status_code == 200
    assert activity_id in {a["id"] for a in client.get("/api/activities?when=anytime").json()["items"]}


@pytest.mark.parametrize("activity_id", UNDATED)
def test_legacy_undated_candidate_is_preserved_but_cannot_be_confirmed(client, plan, activity_id):
    path = f"/api/plans/{plan['id']}"
    # Recreate a candidate legitimately stored by v1.1.0 before the fix.
    with client.app.state.sessions() as db:
        person = db.scalars(select(Participant).where(Participant.plan_id == plan["id"])).one()
        row = Candidate(plan_id=plan["id"], activity_id=activity_id, participant_id=person.id)
        db.add(row)
        db.commit()
        identifier = row.id
    assert client.put(f"{path}/candidates/{identifier}/vote", json={"choice": "yes"}).status_code == 200
    view = client.get(path).json()["candidates"][0]
    assert "confirmed event date" in view["day_problem"]
    assert client.post(path + "/pick", json={"candidate_id": identifier}).status_code == 422
    saved = client.get(path).json()
    assert saved["selected_candidate"] is None and len(saved["candidates"]) == 1
    assert saved["candidates"][0]["my_vote"] == "yes"
    assert saved["candidates"][0]["votes"] == {"yes": 1, "maybe": 0, "no": 0}


def test_newly_unconfirmed_date_is_rechecked_at_confirmation(client, plan):
    path = f"/api/plans/{plan['id']}"
    added = client.post(path + "/candidates", json={"activity_id": "mecca-day"}).json()
    identifier = added["candidates"][0]["id"]
    with client.app.state.sessions() as db:
        activity = db.get(Activity, "mecca-day")
        activity.details = {**activity.details, "date_status": "new_dates_needed"}
        db.commit()
    assert client.post(path + "/pick", json={"candidate_id": identifier}).status_code == 422
    assert client.get(path).json()["selected_candidate"] is None


@pytest.mark.parametrize("activity", [
    idea("independent", "An independent visit"),
    idea("bookable", "A bookable session", kind="service"),
    idea("dated", "A dated event", kind="event", starts_at="2026-11-28T18:00:00+01:00"),
    idea("overnight", "An ongoing overnight event", kind="event", starts_at="2026-11-27T22:00:00+01:00", ends_at="2026-11-28T02:00:00+01:00"),
])
def test_independent_visits_and_confirmed_events_remain_eligible(activity):
    assert plan_day_problem(activity, date(2026, 11, 28), NOW) is None
