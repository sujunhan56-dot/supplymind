# SupplyMind — AI-Driven Supply Chain Resilience Platform

模拟新能源汽车制造企业的供应链异常处理：物料短缺、供应商延期、多工厂库存
不平衡、BOM 多级依赖、替代料、生产订单延期。从异常输入、影响分析、方案
生成、人工审批、执行到回滚的完整闭环（分阶段建设中，见 TASK_BOARD.md）。

**核心原则**：数量计算全部由确定性 Python 代码完成，LLM 不算库存/缺口；
替代料只用数据库中已验证关系；库存修改必须审批、幂等、可回滚、全审计；
BOM 环状依赖检测并阻止计算；数据问题明确报错，不伪造结果。
无任何 LLM API Key 时核心业务可完整演示。

## 当前状态（Phase 1-7 已完成，259 测试；5 天冲刺 2026-12-19 启动，目标 2026-12-24 交付）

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
- 异常上报与生命周期（`app/exception_cases.py`）：系统自动检测异常
  落库同步（缺料/采购延迟/未验证替代料），与人工上报异常共用五状态
  生命周期 待处理→分析中→处置中→已解决→已关闭；系统异常不能手动
  消除，处置执行后重新计算验证自动解决、回滚自动重开；人工异常可
  关联订单进入影响分析→方案→审批→执行闭环，关闭须供应链经理填写
  原因，重复提交幂等，全程历史与审计保留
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
  及上报/详情/analyze/transition/close/plans/generate
  `/bom/{code}/tree`，页面 `/` 与 `/dashboard`
- 测试：259 passed，app 覆盖率 92%（见 TEST_REPORT.md）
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

## 决策分析（阶段一）

异常详情可运行决策分析：按异常类型 Playbook 动态调用只读探查工具，
根据结果决定继续/终止/切换路径，真实轨迹落库可查；候选方案仍由
现有固定策略生成器产生（无 LLM、无 OR-Tools、无自主策略搜索），
落 DRAFT 后仍需人工审批。设备故障/质量/运输异常暂不支持真分析。

## 阶段二多目标优化（SM-017）

- 资源弧目录（替代共享库存池、调拨盈余、加急整单启用）+ OR-Tools MILP
  （SCIP 优先、CBC 回退）epsilon-constraint 生成 Pareto 候选，逐套经
  现有 MRP 引擎二次验证，不一致淘汰并记录原因。
- OR-Tools 为可选依赖（requirements-optimization.txt；开发/CI 在
  requirements-dev.txt）：未安装时系统正常启动，Pareto 模式回退固定
  策略并在结论/轨迹标注 fallback，不冒充优化方案。
- 成本/风险/交期参数为合成规划假设 planning-assumptions-v1，未经真实
  企业费率或风险概率校准。优化器无审批/执行/改库存/回滚权限。
- 种子案例 Pareto：全覆盖 200 台成本 13352 风险 0.30；全覆盖 200 台
  成本 90540 风险 0.20；部分恢复 151 台成本 668；169 台成本 5341。

## 阶段三 3A LLM 增强层（SM-018）

- `app/llm/`：Provider 抽象、MockProvider、NullProvider、OpenAI 兼容
  Provider；结构化异常抽取经 Pydantic 与数据库实体/跨实体校验，幻觉
  实体删除并转澄清，缺失信息不猜测。无 API Key 时明确回退，核心系统
  与阶段二兼容；真实模型调用未实测，不宣称通过。
- Prompt Injection 防护：不可信文本只作 JSON 数据字段，系统指令、工具
  白名单和权限由服务端固定；建议只能在声明分支内重排只读探查，采纳/
  拒绝及原因写入 AgentRun 轨迹。LLM 不审批、执行、改库存或回滚。
- Pareto 解释护栏原语：LLM 只给文本模板与结构化指标引用，数字由服务端
  从真实候选字段渲染；未知引用或数字字面量整段回退模板。完整解释生成
  见下方 3C。设计见 docs/LLM_STAGE3_DESIGN.md。

## 阶段三 3B 多轮澄清（SM-019）

- `app/llm/clarification.py` + `clarification_sessions` 表：规则层
  计算必需槽位与终止条件，最多 2 轮回答；LLM 只组织提问，提问经
  Schema 与护栏校验，失败/越权/注入回退确定性模板。回答重新抽取并
  经数据库实体校验合并；用满 2 轮仍缺失转人工表单，不猜测填充。
- 接口 `POST /llm/clarification/start`、
  `POST /llm/clarification/{code}/answer`、
  `GET /llm/clarification/{code}`。会话落库防客户端重置轮数，历史
  只存哈希与结构化结果，不存原文；澄清不创建异常/方案、不改库存。
- 无 Key 时模板提问 + 确切编码/延期天数的确定性补充仍可完成澄清；
  真实模型未实测。工具建议采纳/拒绝与真实路径改变见 3A 轨迹测试。

## 阶段三 3C Pareto 解释生成（SM-020）

- `app/llm/explanation.py`：LLM 只输出无数字文本模板与
  `MetricReference{candidate_key, field}`；服务端校验候选形状、引用
  存在性、占位符、推荐候选与备选候选覆盖后，从真实候选字段渲染
  数字。阿拉伯/中文数字字面量、幻觉候选、未知字段、越权表述或
  Schema 错误经一次修复重试仍失败时，整段回退确定性比较模板。
- 决策运行可显式 `use_llm_explanation=true`，解释与采纳/回退原因
  写入只读 AgentRun 轨迹；也可调用
  `POST /decision-runs/{run_code}/pareto-explanation`，候选只从已
  落库决策运行读取，客户端不能提交自造指标。优化器回退候选不会
  被冒充为 Pareto 候选。
- 解释标注 planning-assumptions-v1，风险参数不是真实概率；无 Key
  使用模板回退。全部测试为 Mock/Null，真实模型未实测。3D 限流、
  成本、前端与澄清会话硬化未实施。
