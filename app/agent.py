"""Rule-based natural-language agent (Phase 6 / SM-011). No API key needed.

The parser only turns text into a structured intent + slots. Every number in
the answer comes from app.engine / app.plans running on database rows; the
agent never invents quantities, costs or dates. Anything it cannot parse is
returned explicitly as unsupported / needs_clarification with examples of
supported phrasings instead of a guessed answer.

The agent is read-only except optionally persisting DRAFT plans when the
caller explicitly asks (persist_plans=True). It never approves, executes or
rolls back a plan: those stay behind the workflow endpoints and human actors.
"""
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from .engine import EPS, ImpactAnalyzer
from .models import Factory, Material, ProductionOrder, PurchaseOrder, Supplier
from .plans import PlanGenerator, plan_to_dict

EXAMPLES = [
    "电芯供应商延期14天会有什么影响？",
    "上海订单缺多少料？",
    "合肥订单能生产多少台？",
    "为上海订单生成处置方案",
    "生成处置方案",
    "EV-X1 生产200台需要哪些物料？",
    "现在有哪些供应链异常？",
    "检查一下数据完整性",
]

# Keyword aliases -> material code. Longer/more specific aliases first so
# 磷酸铁锂电芯 wins over the generic 电芯. Generic 电芯 maps to the primary
# cell M001; that assumption is disclosed in the response.
ALIASES: list[tuple[str, str]] = [
    ("磷酸铁锂", "M002"), ("三元锂", "M001"), ("域控制器", "M400"),
    ("智能座舱", "M400"), ("电池模组", "M110"), ("动力电池包", "M100"),
    ("电池包", "M100"), ("驱动电机", "M200"), ("电机控制器", "M220"),
    ("永磁体", "M210"), ("磁材", "M210"), ("高强钢板", "M310"),
    ("钢板", "M310"), ("车身", "M300"), ("模组", "M110"),
    ("轮胎", "M500"), ("电芯", "M001"), ("整车", "EV-X1"),
    ("suv", "EV-X1"), ("bms", "M120"),
]

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_number(text: str) -> int | None:
    """Parse small Chinese numerals: 十四 / 二十 / 二十一 / 一百零五."""
    if not text:
        return None
    if text == "十":
        return 10
    total, current = 0, 0
    for ch in text:
        if ch in _CN_DIGITS:
            current = _CN_DIGITS[ch]
        elif ch == "十":
            total += (current or 1) * 10
            current = 0
        elif ch == "百":
            total += (current or 1) * 100
            current = 0
        else:
            return None
    return total + current


def _parse_delay_days(text: str) -> int | None:
    m = re.search(r"(\d+)\s*(天|日|周|星期)", text)
    if m:
        days = int(m.group(1))
        return days * 7 if m.group(2) in ("周", "星期") else days
    m = re.search(r"([零一二两三四五六七八九十百]+)\s*(天|日|周|星期)", text)
    if m:
        n = _cn_number(m.group(1))
        if n is not None:
            return n * 7 if m.group(2) in ("周", "星期") else n
    if "半个月" in text or "半月" in text:
        return None  # ambiguous length; ask instead of assuming 15 days
    return None


def _parse_qty(text: str) -> float | None:
    m = re.search(r"(\d+(?:\.\d+)?)\s*(台|辆|套|件|个)", text)
    if m:
        return float(m.group(1))
    m = re.search(r"([零一二两三四五六七八九十百]+)\s*(台|辆)", text)
    if m:
        n = _cn_number(m.group(1))
        return float(n) if n is not None else None
    return None


class RuleAgent:
    def __init__(self, session: Session):
        self.session = session
        self.analyzer = ImpactAnalyzer(session)
        self.materials = {m.code: m for m in session.scalars(select(Material))}
        self.factories = list(session.scalars(select(Factory)))
        self.orders = list(session.scalars(select(ProductionOrder).where(
            ProductionOrder.status.in_(["planned", "released"])).order_by(
            ProductionOrder.priority, ProductionOrder.due_date)))

    # ---------- entity resolution ----------
    def _material(self, text: str) -> tuple[Material | None, list[str]]:
        assumptions: list[str] = []
        for code, mat in self.materials.items():
            if re.search(rf"(?<![A-Za-z0-9-]){re.escape(code)}(?![A-Za-z0-9-])",
                         text, re.IGNORECASE):
                return mat, assumptions
        lowered = text.lower()
        for alias, code in ALIASES:
            if alias in lowered and code in self.materials:
                if alias == "电芯":
                    assumptions.append("“电芯”按主电芯 M001（三元锂电芯）理解；"
                                       "磷酸铁锂替代电芯请明说")
                return self.materials[code], assumptions
        for mat in self.materials.values():
            if mat.name and mat.name in text:
                return mat, assumptions
        return None, assumptions

    def _supplier_material(self, text: str) -> tuple[Material | None, str | None]:
        """Resolve a named supplier to its (single) open-PO material."""
        for sup in self.session.scalars(select(Supplier)):
            if sup.name in text or sup.code.lower() in text.lower():
                codes = {po.material_id for po in self.session.scalars(
                    select(PurchaseOrder).where(
                        PurchaseOrder.supplier_id == sup.id,
                        PurchaseOrder.status == "open"))}
                if len(codes) == 1:
                    mat = self.session.get(Material, next(iter(codes)))
                    return mat, sup.name
                return None, sup.name
        return None, None

    def _order(self, text: str) -> tuple[ProductionOrder | None, list[str]]:
        assumptions: list[str] = []
        m = re.search(r"WO-\d{4}-\d+", text, re.IGNORECASE)
        if m:
            code = m.group(0).upper()
            for order in self.orders:
                if order.code == code:
                    return order, assumptions
            return None, [f"订单 {code} 不存在或不在计划/已下达状态"]
        for factory in self.factories:
            if factory.city and factory.city in text or factory.name in text:
                mine = [o for o in self.orders if o.factory_id == factory.id]
                if len(mine) == 1:
                    return mine[0], assumptions
                if len(mine) > 1:
                    assumptions.append(
                        f"{factory.name}有 {len(mine)} 个未完成订单，"
                        f"按优先级取 {mine[0].code}")
                    return mine[0], assumptions
                return None, [f"{factory.name}没有未完成生产订单"]
        return None, assumptions

    def _default_at_risk_order(self) -> ProductionOrder | None:
        for order in self.orders:
            if self.analyzer.analyze_order(order)["at_risk"]:
                return order
        return self.orders[0] if self.orders else None

    # ---------- response helpers ----------
    def _ok(self, intent: str, slots: dict, answer: str, result,
            assumptions: list[str] | None = None) -> dict:
        return {"supported": True, "status": "ok", "intent": intent,
                "slots": slots, "answer": answer, "result": result,
                "assumptions": assumptions or [],
                "llm_used": False, "data_source": "synthetic_demo_data",
                "examples": EXAMPLES}

    def _unsupported(self, reason: str, status: str = "unsupported") -> dict:
        return {"supported": False, "status": status, "intent": None,
                "slots": {}, "answer": reason, "result": None,
                "assumptions": [], "llm_used": False,
                "data_source": "synthetic_demo_data", "examples": EXAMPLES}

    # ---------- intents ----------
    def ask(self, text: str, persist_plans: bool = False,
            created_by: str = "agent") -> dict:
        text = (text or "").strip()
        if not text:
            return self._unsupported("输入为空，无法解析。", "needs_clarification")
        # Mutating / out-of-scope requests are refused, never simulated.
        if any(k in text for k in ("批准", "审批通过", "执行方案", "回滚方案",
                                   "删除库存", "修改库存", "直接下单")):
            return self._unsupported(
                "Agent 只做只读分析（可选生成草稿方案），不批准/执行/回滚方案、"
                "不直接改库存；这些必须由人工在审批流程中操作。")
        if any(k in text for k in ("延期", "推迟", "延迟", "晚到", "迟到")):
            return self._supplier_delay(text)
        if any(k in text for k in ("处置方案", "生成方案", "怎么办", "应对方案",
                                   "解决方案")) or (
                "方案" in text and any(k in text for k in ("生成", "给", "做"))):
            return self._generate_plans(text, persist_plans, created_by)
        if any(k in text for k in ("完整性", "数据质量", "数据问题", "检查数据")):
            issues = self.analyzer.integrity_check()
            return self._ok("integrity_check", {},
                            f"数据完整性检查发现 {len(issues)} 个问题"
                            + ("：" + "；".join(i["detail"] for i in issues)
                               if issues else "。"),
                            {"issues": issues})
        if any(k in text for k in ("bom", "BOM", "展开", "需要哪些物料",
                                   "物料清单", "依赖哪些", "由什么组成")):
            return self._bom_expand(text)
        if any(k in text for k in ("总览", "概览", "异常", "风险订单",
                                   "哪些订单", "整体情况")) and not any(
                f.city in text for f in self.factories if f.city):
            return self._overview()
        if any(k in text for k in ("缺多少", "缺口", "缺料", "可产", "能生产",
                                   "能产", "影响", "够不够", "订单")):
            return self._order_impact(text)
        return self._unsupported(
            "无法解析这个问题：规则 Agent 只支持供应商延期影响、订单缺口/"
            "可产、处置方案生成、BOM 展开、异常总览与数据完整性检查。")

    def _supplier_delay(self, text: str) -> dict:
        days = _parse_delay_days(text)
        mat, assumptions = self._material(text)
        supplier_mat, supplier_name = self._supplier_material(text)
        if mat is None:
            mat = supplier_mat
            if supplier_name and mat is None:
                return self._unsupported(
                    f"供应商 {supplier_name} 有多个在途物料，请指明延期的是哪种物料。",
                    "needs_clarification")
        if mat is None:
            return self._unsupported(
                "没识别出延期的物料，请指明物料名称或编码（如电芯、M001）。",
                "needs_clarification")
        if days is None:
            return self._unsupported(
                f"没识别出延期天数，请写明如“{mat.name}延期14天”或“延期两周”"
                "（“半个月”长度不明确，不做假设）。", "needs_clarification")
        if days > 365:
            return self._unsupported("延期天数超过 365 天，超出支持范围。",
                                     "needs_clarification")
        result = self.analyzer.analyze_supplier_delay(mat.id, days)
        parts = []
        for o in result["affected_orders"]:
            parts.append(f"{o['order_code']} 可产 {o['producible_before']:g}→"
                         f"{o['producible_after']:g} 台（计划 {o['planned_qty']:g}）")
        answer = (f"{mat.name}（{mat.code}）在途采购单延期 {days} 天："
                  + ("；".join(parts) if parts else "无受影响的未完成订单")
                  + "。数字由 MRP 引擎按延期前后在途分桶重算。")
        slots = {"material_code": mat.code, "delay_days": days}
        if supplier_name:
            slots["supplier"] = supplier_name
        return self._ok("supplier_delay", slots, answer, result, assumptions)

    def _order_impact(self, text: str) -> dict:
        order, assumptions = self._order(text)
        if order is None:
            if assumptions:
                return self._unsupported("；".join(assumptions),
                                         "needs_clarification")
            order = self._default_at_risk_order()
            if order is None:
                return self._unsupported("当前没有未完成生产订单可分析。")
            assumptions.append(f"未指明订单，默认分析风险最高的 {order.code}；"
                               "可写“上海订单/合肥订单”或订单号指定")
        result = self.analyzer.analyze_order(order)
        leaf = [m for m in result["materials"]
                if m["is_leaf"] and m["net_shortage"] > EPS]
        shortage_text = "、".join(
            f"{m['name']}（{m['code']}）净缺口 {m['net_shortage']:g} {m['unit']}"
            for m in leaf) or "无叶子物料净缺口"
        answer = (f"订单 {order.code} 计划 {result['planned_qty']:g} 台，"
                  f"按交期可产 {result['producible_qty']:g} 台；{shortage_text}。")
        return self._ok("order_impact", {"order_code": order.code},
                        answer, result, assumptions)

    def _generate_plans(self, text: str, persist: bool, created_by: str) -> dict:
        order, assumptions = self._order(text)
        if order is None:
            if assumptions:
                return self._unsupported("；".join(assumptions),
                                         "needs_clarification")
            order = self._default_at_risk_order()
            if order is None:
                return self._unsupported("当前没有未完成生产订单可生成方案。")
            assumptions.append(f"未指明订单，默认对风险最高的 {order.code} 生成方案")
        generator = PlanGenerator(self.session)
        candidates = generator.generate(order)
        if not candidates:
            return self._ok("generate_plans", {"order_code": order.code},
                            f"订单 {order.code} 无叶子物料缺口，无需处置方案。",
                            {"order_code": order.code, "plans": [],
                             "persisted": False}, assumptions)
        if persist:
            plans = generator.persist(order, candidates, created_by=created_by)
            plan_dicts = [plan_to_dict(self.session, p) for p in plans]
        else:
            plan_dicts = candidates
            assumptions.append("方案仅预览未落库；persist_plans=true 时保存为 "
                               "DRAFT 草稿，仍需人工校验/审批才能执行")
        top = candidates[0]
        answer = (f"为订单 {order.code} 生成 {len(candidates)} 套处置方案，"
                  f"推荐「{top['title']}」：可产 {top['producible_before']:g}→"
                  f"{top['producible_after']:g} 台，成本 {top['total_cost']:g} 元，"
                  f"风险分 {top['risk_score']:g}（排序为显式规则，非 LLM 判断）。")
        return self._ok("generate_plans",
                        {"order_code": order.code, "persist_plans": persist},
                        answer,
                        {"order_code": order.code, "plans": plan_dicts,
                         "persisted": persist}, assumptions)

    def _bom_expand(self, text: str) -> dict:
        mat, assumptions = self._material(text)
        if mat is None:
            mat = self.materials.get("EV-X1")
            assumptions.append("未指明产品，默认展开整车 EV-X1")
        qty = _parse_qty(text) or 1.0
        reqs = self.analyzer.bom.expand(mat.id, qty)
        rows = [{"code": r.code, "name": r.name, "kind": r.kind,
                 "unit": r.unit, "gross_qty": r.gross_qty, "level": r.level,
                 "paths": r.paths} for r in reqs]
        leaf = [r for r in rows if r["kind"] == "raw"]
        answer = (f"{mat.name}（{mat.code}）× {qty:g} 的多级 BOM 共 "
                  f"{len(rows)} 种物料（含 {len(leaf)} 种叶子物料），"
                  "毛需求含报废率，由 BOM 引擎展开。")
        return self._ok("bom_expand",
                        {"material_code": mat.code, "qty": qty},
                        answer, {"product": mat.code, "qty": qty,
                                 "requirements": rows}, assumptions)

    def _overview(self) -> dict:
        orders = [self.analyzer.analyze_order(o) for o in self.orders]
        issues = self.analyzer.integrity_check()
        at_risk = [o for o in orders if o["at_risk"]]
        answer = (f"未完成订单 {len(orders)} 个，其中 {len(at_risk)} 个有交期风险"
                  + ("（" + "、".join(
                      f"{o['order_code']} 可产 {o['producible_qty']:g}/"
                      f"{o['planned_qty']:g}" for o in at_risk) + "）"
                     if at_risk else "")
                  + f"；数据完整性问题 {len(issues)} 个。")
        return self._ok("overview", {}, answer,
                        {"orders": orders, "integrity_issues": issues})
