import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import NOW


def add_candidate(client, plan, activity="mecca-day"):
    response = client.post(f"/api/plans/{plan['id']}/candidates", json={"activity_id": activity})
    assert response.status_code == 201
    return response.json()["candidates"][-1]["id"]


def test_invitation_and_guest_join_need_no_account(client, friend, plan):
    assert plan["me"] == {"nickname": "Alex", "is_host": True}
    assert client.get(plan["invite_path"]).status_code == 200
    view = friend.get(f"/api/plans/{plan['id']}").json()
    assert view["me"] is None
    assert "visitor_hash" not in str(view)
    joined = friend.post(f"/api/plans/{plan['id']}/join", json={"nickname": "Sam"}).json()
    assert joined["me"] == {"nickname": "Sam", "is_host": False}
    assert joined["participants"] == ["Alex", "Sam"]


def test_joining_twice_updates_name_without_duplicate_participant(client, friend, plan):
    url = f"/api/plans/{plan['id']}/join"
    friend.post(url, json={"nickname": "Sam"})
    response = friend.post(url, json={"nickname": "Samantha"})
    assert response.json()["participants"] == ["Alex", "Samantha"]


def test_uninvited_participant_cannot_suggest_or_vote(client, friend, plan):
    candidate_id = add_candidate(client, plan)
    base = f"/api/plans/{plan['id']}/candidates"
    assert friend.post(base, json={"activity_id": "fszek-study"}).status_code == 403
    assert friend.put(f"{base}/{candidate_id}/vote", json={"choice": "yes"}).status_code == 403


def test_friends_can_suggest_and_change_vote_without_double_count(client, friend, plan):
    friend.post(f"/api/plans/{plan['id']}/join", json={"nickname": "Sam"})
    candidate_id = add_candidate(friend, plan)
    url = f"/api/plans/{plan['id']}/candidates/{candidate_id}/vote"
    client.put(url, json={"choice": "yes"})
    friend.put(url, json={"choice": "yes"})
    friend.put(url, json={"choice": "yes"})
    result = friend.put(url, json={"choice": "maybe"}).json()
    assert result["candidates"][0]["votes"] == {"yes": 1, "maybe": 1, "no": 0}
    assert result["candidates"][0]["my_vote"] == "maybe"


@pytest.mark.parametrize("choice", ["yes", "maybe", "no"])
def test_withdrawal_clears_only_my_vote_is_idempotent_and_allows_revoting(client, friend, plan, choice):
    base = f"/api/plans/{plan['id']}"
    friend.post(base + "/join", json={"nickname": "Sam"})
    candidate = add_candidate(client, plan)
    path = f"{base}/candidates/{candidate}/vote"
    assert client.put(path, json={"choice": "yes"}).status_code == 200
    assert friend.put(path, json={"choice": choice}).status_code == 200
    for _ in range(2):
        response = friend.delete(path)
        assert response.status_code == 200
        row = response.json()["candidates"][0]
        assert row["my_vote"] is None and row["votes"] == {"yes": 1, "maybe": 0, "no": 0}
        assert len(response.json()["participants"]) == 2
    host_view = client.get(base).json()["candidates"][0]
    assert host_view["my_vote"] == "yes"
    voted = friend.put(path, json={"choice": "maybe"}).json()["candidates"][0]
    assert voted["my_vote"] == "maybe" and voted["votes"] == {"yes": 1, "maybe": 1, "no": 0}


def test_unjoined_visitor_cannot_withdraw_a_participants_vote(client, friend, plan):
    candidate = add_candidate(client, plan)
    path = f"/api/plans/{plan['id']}/candidates/{candidate}/vote"
    client.put(path, json={"choice": "yes"})
    assert friend.delete(path).status_code == 403
    assert client.get(f"/api/plans/{plan['id']}").json()["candidates"][0]["votes"]["yes"] == 1


@pytest.mark.parametrize("target", ["missing", "other-plan"])
def test_withdrawal_requires_a_candidate_in_the_target_plan(client, plan, target):
    candidate = add_candidate(client, plan)
    client.put(f"/api/plans/{plan['id']}/candidates/{candidate}/vote", json={"choice": "yes"})
    if target == "missing":
        base, identifier = f"/api/plans/{plan['id']}", candidate + 999
    else:
        other = client.post("/api/plans", json={"title": "Other plan", "nickname": "Alex", "day": "2026-11-28"}).json()
        base, identifier = f"/api/plans/{other['id']}", candidate
    assert client.delete(f"{base}/candidates/{identifier}/vote").status_code == 404
    assert client.get(f"/api/plans/{plan['id']}").json()["candidates"][0]["my_vote"] == "yes"


def test_unknown_plan_cannot_be_used_for_withdrawal(client):
    assert client.delete("/api/plans/unknown-plan/candidates/1/vote").status_code == 404


def test_cross_origin_withdrawal_is_rejected_without_changing_vote(client, plan):
    candidate = add_candidate(client, plan)
    path = f"/api/plans/{plan['id']}/candidates/{candidate}/vote"
    client.put(path, json={"choice": "yes"})
    assert client.delete(path, headers={"Origin": "https://unrelated.example"}).status_code == 403
    assert client.get(f"/api/plans/{plan['id']}").json()["candidates"][0]["my_vote"] == "yes"


def test_duplicate_suggestion_is_rejected(client, plan):
    add_candidate(client, plan)
    response = client.post(f"/api/plans/{plan['id']}/candidates", json={"activity_id": "mecca-day"})
    assert response.status_code == 409


def test_candidate_from_another_plan_cannot_be_voted_or_picked(client, plan):
    candidate_id = add_candidate(client, plan)
    other = client.post(
        "/api/plans", json={"title": "Other day", "day": "2026-11-29", "nickname": "Alex"}
    ).json()
    base = f"/api/plans/{other['id']}"
    assert (
        client.put(f"{base}/candidates/{candidate_id}/vote", json={"choice": "yes"}).status_code
        == 404
    )
    assert client.post(f"{base}/pick", json={"candidate_id": candidate_id}).status_code == 404


def test_only_creator_can_finalize_and_finalized_plan_is_read_only(client, friend, plan):
    candidate_id = add_candidate(client, plan)
    base = f"/api/plans/{plan['id']}"
    client.put(f"{base}/candidates/{candidate_id}/vote", json={"choice": "yes"})
    friend.post(f"{base}/join", json={"nickname": "Sam"})
    assert friend.post(f"{base}/pick", json={"candidate_id": candidate_id}).status_code == 403
    response = client.post(f"{base}/pick", json={"candidate_id": candidate_id})
    assert response.json()["selected_candidate"] == candidate_id
    assert (
        friend.put(f"{base}/candidates/{candidate_id}/vote", json={"choice": "yes"}).status_code
        == 409
    )
    assert client.post(f"{base}/candidates", json={"activity_id": "fszek-study"}).status_code == 409
    assert client.delete(f"{base}/candidates/{candidate_id}/vote").status_code == 409
    assert client.get(base).json()["candidates"][0]["votes"]["yes"] == 1


def test_plan_dates_and_nicknames_are_validated(client):
    assert (
        client.post(
            "/api/plans", json={"title": "Weekend", "day": "2026-11-21", "nickname": "Alex"}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/plans", json={"title": "Weekend", "day": "2026-11-28", "nickname": "  "}
        ).status_code
        == 422
    )


@pytest.mark.parametrize("activity_id", [None, "a38-zanzibar-20261128"])
def test_last_representable_day_is_validation_error_without_orphan_plan(client, activity_id):
    from sqlalchemy import func, select

    from app.models import Plan

    response = client.post("/api/plans", json={
        "title": "Date boundary", "nickname": "Alex", "day": "9999-12-31", "activity_id": activity_id,
    })
    assert response.status_code == 422
    with client.app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Plan)) == 0


def test_automatic_today_uses_effective_date_before_boundary_validation(client):
    response = client.post("/api/plans", json={
        "title": "Effective today", "nickname": "Alex", "day": "9999-12-31", "use_today": True,
    })
    assert response.status_code == 201
    assert response.json()["day"] == client.get("/api/clock").json()["today"]


def test_large_supported_future_date_is_not_arbitrarily_restricted(client):
    response = client.post("/api/plans", json={
        "title": "Far future", "nickname": "Alex", "day": "9999-12-30",
    })
    assert response.status_code == 201


def test_legacy_boundary_date_is_readable_and_cannot_bypass_shared_eligibility(client, plan):
    from datetime import date

    from app.models import Plan

    identifier = add_candidate(client, plan)
    path = f"/api/plans/{plan['id']}"
    client.put(f"{path}/candidates/{identifier}/vote", json={"choice": "yes"})
    with client.app.state.sessions() as db:
        db.get(Plan, plan["id"]).day = date.max
        db.commit()
    saved = client.get(path)
    assert saved.status_code == 200
    assert saved.json()["candidates"][0]["day_problem"] == "Choose an earlier date."
    assert client.post(path + "/candidates", json={"activity_id": "a38-zanzibar-20261128"}).status_code == 422
    assert client.post(path + "/pick", json={"candidate_id": identifier}).status_code == 422
    final = client.get(path).json()
    assert final["selected_candidate"] is None and final["candidates"][0]["my_vote"] == "yes"


def test_cross_origin_mutations_are_rejected(client):
    response = client.post(
        "/api/plans",
        headers={"Origin": "https://unrelated.example"},
        json={"title": "Weekend", "day": "2026-11-28", "nickname": "Alex"},
    )
    assert response.status_code == 403


def test_unknown_plan_is_not_found(client):
    assert client.get("/api/plans/not-a-real-link").status_code == 404


def test_plan_and_votes_survive_application_restart(tmp_path):
    url = f"sqlite:///{tmp_path / 'persistent.db'}"
    with TestClient(create_app(url, clock=lambda: NOW)) as first:
        plan = first.post(
            "/api/plans", json={"title": "Keep this plan", "day": "2026-11-28", "nickname": "Alex"}
        ).json()
        candidate_id = add_candidate(first, plan)
        first.put(f"/api/plans/{plan['id']}/candidates/{candidate_id}/vote", json={"choice": "yes"})
    with TestClient(create_app(url, clock=lambda: NOW)) as second:
        result = second.get(f"/api/plans/{plan['id']}").json()
        assert result["title"] == "Keep this plan"
        assert result["candidates"][0]["votes"]["yes"] == 1


def test_withdrawn_vote_stays_removed_after_restart_and_membership_survives(tmp_path):
    url = f"sqlite:///{tmp_path / 'withdrawal.db'}"
    with TestClient(create_app(url, clock=lambda: NOW)) as host:
        plan = host.post("/api/plans", json={"title": "Keep my choice", "day": "2026-11-28", "nickname": "Alex"}).json()
        candidate = add_candidate(host, plan)
        path = f"/api/plans/{plan['id']}/candidates/{candidate}/vote"
        host.put(path, json={"choice": "yes"})
        assert host.delete(path).status_code == 200
        cookies = dict(host.cookies)
    with TestClient(create_app(url, clock=lambda: NOW)) as restored:
        restored.cookies.update(cookies)
        row = restored.get(f"/api/plans/{plan['id']}").json()["candidates"][0]
        assert row["my_vote"] is None and sum(row["votes"].values()) == 0
        assert restored.put(path, json={"choice": "maybe"}).json()["candidates"][0]["my_vote"] == "maybe"


def test_production_requires_shared_database(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    try:
        create_app("sqlite://")
    except RuntimeError as error:
        assert "shared PostgreSQL" in str(error)
    else:
        raise AssertionError("Production must not use a per-replica SQLite database")
