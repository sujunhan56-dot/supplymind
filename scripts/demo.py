"""End-to-end demo on an in-memory copy of the synthetic dataset.

Walks the full loop with real code paths only: seed -> order impact ->
supplier-delay what-if -> rule agent (no key) -> plan generation ->
validate/submit/approve (separation of duties) -> execute (idempotent)
-> rollback, asserting inventory returns exactly to its pre-execute
snapshot. Nothing touches the on-disk demo database.

Run: .venv/bin/python scripts/demo.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app import workflow  # noqa: E402
from app.agent import RuleAgent  # noqa: E402
from app.db import init_db, make_engine  # noqa: E402
from app.engine import ImpactAnalyzer  # noqa: E402
from app.models import AuditLog, Inventory, Material, ProductionOrder  # noqa: E402
from app.plans import PlanGenerator  # noqa: E402
from app.seed import seed  # noqa: E402


def _inventory_snapshot(session) -> dict[tuple[int, int], tuple[float, float]]:
    return {(i.factory_id, i.material_id): (i.on_hand, i.allocated)
            for i in session.scalars(select(Inventory))}


def run_demo() -> dict:
    """Run the loop and return the headline numbers (all synthetic data)."""
    session_factory = init_db(make_engine("sqlite:///:memory:"))
    with session_factory() as session:
        seed(session)
        analyzer = ImpactAnalyzer(session)
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.code == "WO-2027-001"))
        impact = analyzer.analyze_order(order)

        cell = session.scalar(select(Material).where(Material.code == "M001"))
        delay = analyzer.analyze_supplier_delay(cell.id, 14)
        delay_sh = next(o for o in delay["affected_orders"]
                        if o["order_code"] == "WO-2027-001")

        agent_answer = RuleAgent(session).ask(
            "电芯供应商延期14天会有什么影响？")["answer"]

        generator = PlanGenerator(session)
        candidates = generator.generate(order)
        plans = generator.persist(order, candidates, created_by="demo-planner")
        top = plans[0]  # persist() keeps ranked order; rank 1 first

        before = _inventory_snapshot(session)
        workflow.validate_plan(session, top.id, actor="demo-planner")
        workflow.submit_plan(session, top.id, actor="demo-planner")
        workflow.approve_plan(session, top.id, actor="demo-approver")
        executed = workflow.execute_plan(
            session, top.id, actor="demo-planner",
            idempotency_key="demo-execute-1")
        replay = workflow.execute_plan(
            session, top.id, actor="demo-planner",
            idempotency_key="demo-execute-1")
        changed = _inventory_snapshot(session) != before
        rolled_back = workflow.rollback_plan(
            session, top.id, actor="demo-planner",
            idempotency_key="demo-rollback-1")
        restored = _inventory_snapshot(session) == before
        audit_entries = len(list(session.scalars(select(AuditLog))))

        summary = {
            "order_code": impact["order_code"],
            "planned_qty": impact["planned_qty"],
            "producible_qty": impact["producible_qty"],
            "leaf_shortages": impact["leaf_shortages"],
            "delay_14d_producible_after": delay_sh["producible_after"],
            "agent_answer": agent_answer,
            "candidate_strategies": [c["strategy"] for c in candidates],
            "recommended_strategy": candidates[0]["strategy"],
            "recommended_producible_after": candidates[0]["producible_after"],
            "recommended_total_cost": candidates[0]["total_cost"],
            "executed_status": executed["status"],
            "execute_replay_idempotent": bool(replay.get("idempotent_replay")),
            "inventory_changed_by_execute": changed,
            "rolled_back_status": rolled_back["status"],
            "inventory_restored_by_rollback": restored,
            "audit_entries": audit_entries,
        }
        assert summary["inventory_changed_by_execute"]
        assert summary["inventory_restored_by_rollback"]
        assert summary["execute_replay_idempotent"]
        return summary


def main() -> None:
    s = run_demo()
    print("SupplyMind 端到端演示（合成数据，内存库，不改演示库）")
    print(f"1. 订单 {s['order_code']} 计划 {s['planned_qty']:.0f} 台，"
          f"按交期可产 {s['producible_qty']:.0f} 台，"
          f"叶子缺口 {', '.join(s['leaf_shortages'])}")
    print(f"2. 电芯再延期 14 天：可产降至 "
          f"{s['delay_14d_producible_after']:.0f} 台")
    print(f"3. 规则 Agent（无 Key）：{s['agent_answer']}")
    print(f"4. 候选方案 {s['candidate_strategies']}；推荐 "
          f"{s['recommended_strategy']}，模拟可产 "
          f"{s['recommended_producible_after']:.0f} 台，"
          f"成本 {s['recommended_total_cost']:.0f} 元")
    print(f"5. 校验→提交→审批（职责分离）→执行：{s['executed_status']}；"
          f"同幂等键重放不重复应用：{s['execute_replay_idempotent']}")
    print(f"6. 回滚：{s['rolled_back_status']}；库存精确恢复："
          f"{s['inventory_restored_by_rollback']}；"
          f"审计日志 {s['audit_entries']} 条")


if __name__ == "__main__":
    main()
