# SupplyMind — AI-Driven Supply Chain Resilience Platform

模拟新能源汽车制造企业的供应链异常处理：物料短缺、供应商延期、多工厂库存
不平衡、BOM 多级依赖、替代料、生产订单延期。从异常输入、影响分析、方案
生成、人工审批、执行到回滚的完整闭环（分阶段建设中，见 TASK_BOARD.md）。

**核心原则**：数量计算全部由确定性 Python 代码完成，LLM 不算库存/缺口；
替代料只用数据库中已验证关系；库存修改必须审批、幂等、可回滚、全审计；
BOM 环状依赖检测并阻止计算；数据问题明确报错，不伪造结果。
无任何 LLM API Key 时核心业务可完整演示。

## 当前状态（Phase 1-7 已完成，159 测试；5 天冲刺 2026-12-19 启动，目标 2026-12-24 交付）

- 数据模型：工厂/产线/物料/多级 BOM/库存/供应商/采购订单（在途）/
  生产订单/替代料关系/审计日志（SQLAlchemy + SQLite）
- 可复现合成数据集：上海+合肥双工厂、纯电 SUV 三级 BOM、电芯短缺、
  供应商延期、库存不平衡、已验证/未验证替代料（`app/seed.py`，合成数据）
- 影响分析引擎：多级 BOM 展开、MRP 净需求（可用库存=现存-已分配-安全
  库存、在途按交期分桶）、净缺口、可产数量（二分搜索）、供应商延期
  前后对比、BOM 环检测、数据完整性检查（`app/engine.py`）
- 方案引擎：替代料（仅已验证）/跨厂调拨（保护调出厂）/采购加急/拆分
  交付/组合共 5 套候选，成本-交期-风险显式规则排序，MRP 模拟验证
  可产数（`app/plans.py`；成本假设见 DECISIONS.md D9/D10）
- 审批执行：DRAFT→VALIDATED→PENDING_APPROVAL→APPROVED→EXECUTED→
  ROLLED_BACK，职责分离、幂等键、乐观锁、事务执行、快照补偿回滚、
  全审计（`app/workflow.py`）
- 规则 Agent（无 Key，`app/agent.py`）：自然语言→结构化意图→调用
  engine/plans 真实计算，如“电芯供应商延期14天”“上海订单缺多少料”
  “生成处置方案”；无法解析明确返回不支持+可支持问法示例，绝不编造
  数字，不批准/执行/回滚。端点 `POST /agent/ask`、`GET /agent/capabilities`
- 业务界面（`app/static/index.html`）：左侧导航九模块——工作台、生产
  订单、物料管理、BOM 管理、采购管理、异常管理、处置方案、审批中心、
  系统审计；异常详情串联影响分析、方案生成、审批、执行、回滚与审计。
  数据全部来自 JSON API。技术形态是 FastAPI 静态托管的原生 HTML/JS
  单页（无构建链、无 CDN），**不是 React**；冲刺后如迁 React+Vite，
  API 契约不变
- API：`/health` `/overview` `/bom/{code}/expand` `/orders/{code}/impact`
  `/events/supplier-delay/analyze` `/integrity`
  `/orders/{code}/plans/generate` `/plans` `/plans/{id}` 及
  validate/submit/approve/reject/execute/rollback、`/audit-logs`、
  `/agent/ask` `/agent/capabilities` `/executions` `/workbench`
  `/production-orders` `/materials` `/purchase-orders` `/exceptions`
  `/bom/{code}/tree`，页面 `/` 与 `/dashboard`
- 测试：159 passed，app 覆盖率 94%（见 TEST_REPORT.md）
- 端到端演示脚本 `scripts/demo.py`：内存库跑通影响分析→延期模拟→
  Agent→方案→审批→执行（幂等）→回滚恢复，不改演示库

演示数字（合成数据实测）：上海订单 WO-2027-001 计划 200 台、按交期可产
140 台（电芯净缺口 46296 + 域控制器缺 5）；组合方案（替代+调拨）模拟
可产 200 台全覆盖；电芯供应商再延期 14 天可产降至 64 台。

## 界面截图

![工作台](screenshots/dashboard-home.png)

![异常详情与影响分析](screenshots/dashboard-exception.png)

![BOM 物料需求](screenshots/dashboard-bom.png)

![处置方案对比](screenshots/dashboard-plans.png)

截图为本地运行的真实页面，数据来自合成数据集（见上文）；方案截图为
生成后的草稿状态。

## 快速开始

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
.venv/bin/python scripts/demo.py   # 端到端闭环演示（合成数据）
.venv/bin/uvicorn app.main:app --reload   # Dashboard http://127.0.0.1:8000/ ，API 文档 /docs
```

Docker（镜像未实测：本环境无 Docker，见 BLOCKERS.md；Dockerfile 已含
非 root 用户与 /health 健康检查，.dockerignore 已排除本地状态）：
`docker compose up --build`

## 文档

PROJECT_PLAN.md / TASK_BOARD.md / DECISIONS.md / DEVLOG.md /
TEST_REPORT.md / BLOCKERS.md / docs/ARCHITECTURE.md /
docs/DEMO.md（5 分钟演示路径与发布前待验证清单）
