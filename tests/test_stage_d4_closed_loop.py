"""Stage D-4: full business closed-loop regression through the API.

Exception discovery -> impact -> decision/Pareto -> plan generation
(idempotent) -> comparison fields -> validate/submit -> approve
(duty separation) -> execute (idempotent replay) -> audit -> rollback
(idempotent replay), plus version-conflict, reject-reason, unapproved
execute and invalid rollback boundaries. Page shell and API state are
checked for consistency; synthetic seed data only.
"""
import os
import uuid

os.environ["SUPPLYMIND_DATABASE_URL"] = "sqlite:///:memory:"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

client = TestClient(app)
RUN = uuid.uuid4().hex[:12]


def _materials_snapshot():
    rows = client.get("/materials").json()["materials"]
    return {(m["code"], inv["factory_code"]):
            (inv["on_hand"], inv["allocated"])
            for m in rows for inv in m["inventory"]}


def test_full_closed_loop_via_api():
    # Page shell serves the same product the API backs.
    page = client.get("/")
    assert page.status_code == 200
    for marker in ("工作台", "异常管理", "处置方案", "审批中心"):
        assert marker in page.text

    # 1. Exception discovery (manual report, idempotent on repeat).
    payload = {
        "type": "供应商延期", "material_code": "M001",
        "factory_code": "F-SH", "risk_level": "高",
        "description": "D-4 闭环回归：电芯供应商延期",
        "reporter": "planner", "order_code": "WO-2027-001",
        "idempotency_key": f"d4-report-{RUN}"}
    resp = client.post("/exceptions", json=payload)
    assert resp.status_code == 201, resp.text
    case = resp.json()
    code = case["id"]
    again = client.post("/exceptions", json=payload)
    assert again.json()["id"] == code
    assert again.json()["created"] is False

    # 2. Impact analysis: deterministic shortage numbers present.
    resp = client.post(f"/exceptions/{code}/analyze",
                       json={"actor": "planner"})
    assert resp.status_code == 200, resp.text
    detail = resp.json()
    assert detail["impact"]["planned_qty"] == 200
    assert detail["impact"]["producible_qty"] < 200
    assert detail["impact"]["leaf_shortages"]

    # 3. Decision run: Pareto + business timeline, template-labelled
    #    explanation (no LLM key in tests, never faked).
    resp = client.post(f"/exceptions/{code}/decision-runs", json={
        "actor": "planner", "optimization_mode": "pareto",
        "structured_params": {"delay_days": 14},
        "use_llm_explanation": True})
    assert resp.status_code == 201, resp.text
    run = resp.json()
    assert run["status"] == "COMPLETED"
    assert len(run["timeline"]) >= 5
    assert all("{" not in s["result"] for s in run["timeline"])
    resp = client.post(
        f"/decision-runs/{run['run_code']}/pareto-explanation",
        json={"actor": "planner"})
    assert resp.status_code == 200, resp.text
    expl = resp.json()["explanation"]
    assert expl["llm_used"] is False
    assert expl["assumption_version"] == "planning-assumptions-v1"

    # 4. Plan generation: duplicate request replays the same batch.
    gen = {"actor": "planner", "idempotency_key": f"d4-gen-{RUN}"}
    first = client.post(f"/exceptions/{code}/plans/generate", json=gen)
    assert first.status_code == 200, first.text
    plans = first.json()["generated_plans"]
    assert len(plans) == 5
    second = client.post(f"/exceptions/{code}/plans/generate", json=gen)
    assert second.json()["idempotent_replay"] is True
    assert [p["id"] for p in second.json()["generated_plans"]] == \
        [p["id"] for p in plans]

    # 5. Comparison fields: cost/lead/risk + assumption labelling.
    for plan in plans:
        assert plan["status"] == "DRAFT"
        assert plan["total_cost"] is not None
        assert plan["producible_after"] is not None
    combined = next(p for p in plans if p["strategy"] == "combined")
    assert combined["producible_after"] == 200
    pid, version = combined["id"], combined["version"]

    # Boundary: unapproved execute and invalid rollback are refused.
    resp = client.post(f"/plans/{pid}/execute", json={
        "actor": "manager", "idempotency_key": f"d4-early-{RUN}"})
    assert resp.status_code == 422
    resp = client.post(f"/plans/{pid}/rollback", json={
        "actor": "manager", "idempotency_key": f"d4-early-rb-{RUN}"})
    assert resp.status_code == 422
    # Boundary: stale version conflicts.
    resp = client.post(f"/plans/{pid}/validate", json={
        "actor": "planner", "expected_version": 999})
    assert resp.status_code == 409

    # 6. Validate -> submit -> duty separation -> approve.
    for verb in ("validate", "submit"):
        resp = client.post(f"/plans/{pid}/{verb}", json={
            "actor": "planner", "expected_version": version})
        assert resp.status_code == 200, resp.text
        version = resp.json()["version"]
    resp = client.post(f"/plans/{pid}/approve", json={
        "actor": "planner", "expected_version": version})
    assert resp.status_code in (403, 422), resp.text  # creator != approver
    resp = client.post(f"/plans/{pid}/approve", json={
        "actor": "manager", "expected_version": version})
    assert resp.status_code == 200, resp.text
    version = resp.json()["version"]
    assert resp.json()["status"] == "APPROVED"

    # 7. Execute: inventory changes once; same-key replay is a no-op;
    #    same key with a different actor is refused without leaking.
    before = _materials_snapshot()
    exec_payload = {"actor": "manager",
                    "idempotency_key": f"d4-exec-{RUN}",
                    "expected_version": version}
    resp = client.post(f"/plans/{pid}/execute", json=exec_payload)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "EXECUTED"
    after_exec = _materials_snapshot()
    assert after_exec != before
    resp = client.post(f"/plans/{pid}/execute", json=exec_payload)
    assert resp.json()["idempotent_replay"] is True
    assert _materials_snapshot() == after_exec
    resp = client.post(f"/plans/{pid}/execute", json={
        **exec_payload, "actor": "other-manager"})
    assert resp.status_code == 409
    assert _materials_snapshot() == after_exec

    # 8. Audit: execute recorded; plan state consistent via API.
    logs = client.get("/audit-logs", params={"limit": 500}).json()["logs"]
    assert any(log["action"] == "execute" for log in logs)
    assert client.get(f"/plans/{pid}").json()["status"] == "EXECUTED"

    # 9. Rollback restores inventory exactly; replay is a no-op.
    current = client.get(f"/plans/{pid}").json()
    rb_payload = {"actor": "manager",
                  "idempotency_key": f"d4-rb-{RUN}",
                  "expected_version": current["version"]}
    resp = client.post(f"/plans/{pid}/rollback", json=rb_payload)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "ROLLED_BACK"
    assert _materials_snapshot() == before
    resp = client.post(f"/plans/{pid}/rollback", json=rb_payload)
    assert resp.json()["idempotent_replay"] is True
    assert _materials_snapshot() == before
    logs = client.get("/audit-logs", params={"limit": 500}).json()["logs"]
    assert any(log["action"] == "rollback" for log in logs)


def test_reject_requires_reason_and_returns_to_draft():
    gen = {"created_by": "planner",
           "idempotency_key": f"d4-reject-gen-{RUN}"}
    resp = client.post("/orders/WO-2027-001/plans/generate", json=gen)
    assert resp.status_code == 200, resp.text
    plan = resp.json()["plans"][1]
    pid, version = plan["id"], plan["version"]
    for verb in ("validate", "submit"):
        resp = client.post(f"/plans/{pid}/{verb}", json={
            "actor": "planner", "expected_version": version})
        assert resp.status_code == 200, resp.text
        version = resp.json()["version"]
    for bad_reason in ("", "   "):
        resp = client.post(f"/plans/{pid}/reject", json={
            "actor": "manager", "expected_version": version,
            "reason": bad_reason})
        assert resp.status_code == 422, resp.text
    resp = client.post(f"/plans/{pid}/reject", json={
        "actor": "manager", "expected_version": version,
        "reason": "D-4 回归：成本口径需复核"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "DRAFT"  # not a terminal REJECTED
    history = resp.json().get("history") or []
    assert any("成本口径需复核" in str(h) for h in history) or \
        "成本口径需复核" in resp.text
