"""Phase 11 Task 9: a paid call is bound to exactly what was authorized, at invocation time."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from backend.api import routes
from backend.database.models import AIGenerationJob
from backend.settings import settings
from backend.tests.orchestration_support import orch  # noqa: F401 - pytest fixture
from backend.tests.test_phase10_fixes import (  # noqa: F401
    SHA,
    _detail,
    _openai,
    _report,
    _start,
    real_app,
)


def _scope(facts, commit=SHA, model="gpt-test", ceiling=0.05):
    return {
        "input_fingerprint": routes.listing_input_fingerprint(facts, commit),
        "commit_sha": commit,
        "model": model,
        "max_cost_usd": ceiling,
    }


def test_scope_check_rejects_changed_inputs_model_commit_and_ceiling(monkeypatch):
    facts = {"application_name": "Real Game"}
    monkeypatch.setattr(settings, "ai_max_generation_cost_usd", 0.05)
    token = routes.PAID_GENERATION_SCOPE.set(_scope(facts))
    try:
        routes._verify_paid_scope(facts, SHA, "gpt-test")
        for args in (
            ({"application_name": "Edited after approval"}, SHA, "gpt-test"),
            (facts, "f" * 40, "gpt-test"),
            (facts, SHA, "gpt-other"),
        ):
            with pytest.raises(HTTPException) as changed:
                routes._verify_paid_scope(*args)
            assert changed.value.status_code == 409
        monkeypatch.setattr(settings, "ai_max_generation_cost_usd", 0.50)
        with pytest.raises(HTTPException):
            routes._verify_paid_scope(facts, SHA, "gpt-test")
    finally:
        routes.PAID_GENERATION_SCOPE.reset(token)


def test_without_an_orchestrated_scope_the_check_is_inert():
    routes._verify_paid_scope({"anything": True}, None, "model")


def test_inputs_changed_between_authorization_and_invocation_never_reach_the_provider(
    real_app, monkeypatch  # noqa: F811
):
    env = real_app
    _openai(monkeypatch)
    monkeypatch.setattr(settings, "ai_monthly_budget_usd", 5.0)
    _report(env, env.real_id, env.connection_id, SHA)
    run = _start(env, env.real_base, "generate_store_listing", "local").json()
    env.engine.run_until_idle()
    request = next(
        item
        for item in _detail(env, env.real_base, run["id"])["approvals"]
        if item["kind"] == "ai_generation_cost"
    )
    decided = env.client.post(
        f"{env.real_base}/approvals/{request['id']}/decision",
        headers=env.headers,
        json={
            "decision": "approve",
            "fingerprint": request["fingerprint"],
            "acknowledge_no_external_authorization": True,
        },
    )
    assert decided.status_code == 200, decided.text

    # The facts the route would send differ from what was fingerprinted and approved
    # (an edit that lands between the step's check and the provider call).
    original = routes.confirmed_facts
    monkeypatch.setattr(
        routes,
        "confirmed_facts",
        lambda facts: {**original(facts), "application_name": "Changed after approval"},
    )
    called = []
    monkeypatch.setattr(routes, "generate_openai", lambda *a, **k: called.append(a))
    env.engine.run_until_idle()
    assert called == []
    with env.factory() as db:
        assert db.scalar(select(func.count()).select_from(AIGenerationJob)) == 0
    step = next(
        item for item in _detail(env, env.real_base, run["id"])["steps"] if item["key"] == "generate_listing"
    )
    assert step["state"] == "waiting_developer_input", step
    assert "changed after authorization" in (step.get("waiting_reason") or "") + " ".join(
        step.get("missing_inputs") or []
    ), step


def _approve_cost(env, run_id):
    request = next(
        item
        for item in _detail(env, env.real_base, run_id)["approvals"]
        if item["kind"] == "ai_generation_cost" and item["state"] == "pending"
    )
    decided = env.client.post(
        f"{env.real_base}/approvals/{request['id']}/decision",
        headers=env.headers,
        json={
            "decision": "approve",
            "fingerprint": request["fingerprint"],
            "acknowledge_no_external_authorization": True,
        },
    )
    assert decided.status_code == 200, decided.text
    return request


def test_provider_failure_requires_a_new_authorization_instead_of_replaying_forever(
    real_app, monkeypatch  # noqa: F811
):
    from backend.database.models import OrchestrationCostReservation

    env = real_app
    _openai(monkeypatch)
    monkeypatch.setattr(settings, "ai_monthly_budget_usd", 5.0)
    _report(env, env.real_id, env.connection_id, SHA)
    run = _start(env, env.real_base, "generate_store_listing", "local").json()
    env.engine.run_until_idle()
    first = _approve_cost(env, run["id"])

    def provider_down(*_args, **_kwargs):
        raise RuntimeError("provider returned 503")

    monkeypatch.setattr(routes, "generate_openai", provider_down)
    env.engine.run_until_idle()
    with env.factory() as db:
        rows = db.scalars(select(OrchestrationCostReservation).order_by(OrchestrationCostReservation.created_at)).all()
        assert rows[0].state == "failed"
        # A fresh request with its own operation (and idempotency) key awaits approval.
        assert len(rows) == 2 and rows[1].state == "requested"
        assert rows[1].operation_key == rows[0].operation_key + ":r1"
    pending = [
        item
        for item in _detail(env, env.real_base, run["id"])["approvals"]
        if item["kind"] == "ai_generation_cost" and item["state"] == "pending"
    ]
    assert len(pending) == 1 and pending[0]["id"] != first["id"]
    # Approving the new request leads to a new provider call, not a replayed failure.
    calls = []
    monkeypatch.setattr(routes, "generate_openai", lambda *a, **k: calls.append(a) or provider_down())
    _approve_cost(env, run["id"])
    env.engine.run_until_idle()
    assert len(calls) == 1
