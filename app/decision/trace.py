"""AgentRun / AgentToolCall persistence and replay-check.

Replay-check only verifies recorded hashes and whether current
business data still matches the run snapshot. It never re-executes
tools and never repeats writes; it is not a full execution replay.
"""
from __future__ import annotations

import datetime as dt
import json

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import AgentRun, AgentToolCall, Plan
from .context import canonical_hash, snapshot_hash
from .timeline import build_timeline


def create_run(session: Session, *, case, playbook: str, version: str,
               actor: str, context: dict, strategy_params: dict,
               idempotency_key: str | None) -> AgentRun:
    seq = (session.scalar(select(func.count(AgentRun.id))) or 0) + 1
    code = f"AGT-{seq:04d}"
    while session.scalar(select(AgentRun).where(AgentRun.code == code)):
        seq += 1
        code = f"AGT-{seq:04d}"
    run = AgentRun(
        code=code, exception_case_id=case.id, order_id=case.order_id,
        playbook=playbook, playbook_version=version, status="RUNNING",
        actor=actor, input_context=json.dumps(context, ensure_ascii=False),
        context_hash=context.get("context_hash", ""),
        snapshot_hash=snapshot_hash(session),
        strategy_params=json.dumps(strategy_params, ensure_ascii=False),
        idempotency_key=idempotency_key or None)
    session.add(run)
    session.commit()
    session.refresh(run)
    return run


def make_recorder(session: Session, run: AgentRun):
    seq = [0]

    def record(spec, payload, input_hash, output, status, reason,
               duration_ms, error_code):
        seq[0] += 1
        summary = output if len(json.dumps(output, ensure_ascii=False,
                                           default=str)) <= 6000 else {
            "truncated": True,
            "keys": sorted(output.keys()) if isinstance(output, dict) else []}
        session.add(AgentToolCall(
            run_id=run.id, seq=seq[0], tool_name=spec.name,
            tool_version=spec.version, permission=spec.permission,
            input_json=json.dumps(payload, ensure_ascii=False),
            input_hash=input_hash,
            output_summary_json=json.dumps(summary, ensure_ascii=False,
                                           default=str),
            output_hash=canonical_hash(output), status=status,
            decision_reason=reason[:1024], error_code=error_code,
            duration_ms=duration_ms))
        run.tool_call_count = seq[0]
        session.commit()

    return record


def finish_run(session: Session, run: AgentRun, status: str,
               conclusion: dict, duration_ms: float,
               error_code: str = "", error_detail: str = "",
               recommended_plan_id: int | None = None) -> AgentRun:
    run.status = status
    run.conclusion = json.dumps(conclusion, ensure_ascii=False, default=str)
    run.duration_ms = duration_ms
    run.error_code = error_code
    run.error_detail = error_detail[:2048]
    run.recommended_plan_id = recommended_plan_id
    run.finished_at = dt.datetime.now(dt.timezone.utc)
    session.commit()
    session.refresh(run)
    return run


def run_to_dict(session: Session, run: AgentRun) -> dict:
    calls = session.scalars(select(AgentToolCall).where(
        AgentToolCall.run_id == run.id).order_by(AgentToolCall.seq))
    plans = [p.code for p in session.scalars(select(Plan).where(
        Plan.agent_run_id == run.id).order_by(Plan.id))]
    trace = [{
            "seq": c.seq, "tool": c.tool_name, "tool_version": c.tool_version,
            "permission": c.permission,
            "input": json.loads(c.input_json or "{}"),
            "input_hash": c.input_hash,
            "output": json.loads(c.output_summary_json or "{}"),
            "output_hash": c.output_hash, "status": c.status,
            "decision_reason": c.decision_reason,
            "error_code": c.error_code, "duration_ms": c.duration_ms,
        } for c in calls]
    conclusion = json.loads(run.conclusion or "{}")
    return {
        "run_code": run.code, "status": run.status,
        "playbook": run.playbook, "playbook_version": run.playbook_version,
        "actor": run.actor,
        "input_context": json.loads(run.input_context or "{}"),
        "context_hash": run.context_hash,
        "snapshot_hash": run.snapshot_hash,
        "strategy_params": json.loads(run.strategy_params or "{}"),
        "conclusion": conclusion,
        "error_code": run.error_code, "error_detail": run.error_detail,
        "tool_call_count": run.tool_call_count,
        "duration_ms": run.duration_ms,
        "plan_codes": plans,
        "trace": trace,
        "timeline": build_timeline(trace, conclusion, run.status),
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    }


def replay_check(session: Session, run: AgentRun) -> dict:
    """Verify historical record consistency; no tool/write re-execution."""
    differences = []
    calls = list(session.scalars(select(AgentToolCall).where(
        AgentToolCall.run_id == run.id).order_by(AgentToolCall.seq)))
    for c in calls:
        payload = json.loads(c.input_json or "{}")
        expect = canonical_hash({"tool": c.tool_name,
                                 "version": c.tool_version, "input": payload})
        if expect != c.input_hash:
            differences.append(f"step {c.seq} input_hash 不一致")
        output = json.loads(c.output_summary_json or "{}")
        if not output.get("truncated") and canonical_hash(output) != c.output_hash:
            differences.append(f"step {c.seq} output_hash 不一致")
    current_snapshot = snapshot_hash(session)
    data_drift = current_snapshot != run.snapshot_hash
    if data_drift:
        differences.append("当前业务数据快照与运行时不一致（数据已变化）")
    return {
        "run_code": run.code, "consistent": not differences,
        "data_drift": data_drift, "differences": differences,
        "snapshot_hash_at_run": run.snapshot_hash,
        "snapshot_hash_now": current_snapshot,
        "note": "replay-check 只校验历史哈希与数据漂移，不重跑工具、"
                "不重复写入，不是完整执行回放",
    }
