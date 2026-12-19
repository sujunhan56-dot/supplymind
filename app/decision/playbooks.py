"""Playbooks: per exception type, allowed tools and support level.

Stage-1 capability口径: dynamic orchestration + tool calls + result
feedback + traceable analysis. Candidate generation still uses the
existing fixed strategy set; no OR-Tools, no strategy search, no LLM.
"""
PLAYBOOK_VERSION = "1"

READ_TOOLS = ["get_exception_context", "analyze_order_impact",
              "analyze_supplier_delay", "probe_substitutes",
              "probe_transfers", "probe_expedites", "compare_plans"]
ALL_TOOLS = READ_TOOLS + ["generate_candidate_plans", "persist_draft_plans"]

PLAYBOOKS = {
    "物料短缺": {"name": "material_shortage", "supported": True,
                 "tools": ALL_TOOLS},
    "供应商延期": {"name": "supplier_delay", "supported": True,
                   "tools": ALL_TOOLS},
    "采购到货延迟": {"name": "supplier_delay", "supported": True,
                     "tools": ALL_TOOLS},
    "替代料未验证": {"name": "unvalidated_substitute", "supported": True,
                     "tools": ALL_TOOLS},
    "设备故障": {"name": "equipment_failure", "supported": False,
                 "tools": ["get_exception_context"],
                 "missing": ["停机日历", "替代产线", "生产排程"]},
    "来料质量异常": {"name": "quality_issue", "supported": False,
                     "tools": ["get_exception_context"],
                     "missing": ["批次记录", "质检状态", "隔离库存"]},
    "质量问题": {"name": "quality_issue", "supported": False,
                 "tools": ["get_exception_context"],
                 "missing": ["批次记录", "质检状态", "隔离库存"]},
    "物流异常": {"name": "transport_delay", "supported": False,
                 "tools": ["get_exception_context"],
                 "missing": ["发运单", "运输线路", "承运时效"]},
    "运输延误": {"name": "transport_delay", "supported": False,
                 "tools": ["get_exception_context"],
                 "missing": ["发运单", "运输线路", "承运时效"]},
}

STRATEGY_PARAMS = {
    "scoring": {"fulfilment": 70, "cost": 20, "risk": 10},
    "strategy_space": "fixed_existing_five",
    "optimizer": None, "llm": None,
    "tool_budget": 12, "time_budget_s": 10,
}
