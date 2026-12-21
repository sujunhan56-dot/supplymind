# SupplyMind 架构

模块化单体。FastAPI + SQLAlchemy + SQLite（可换 PostgreSQL）+ NetworkX。
前端为 FastAPI 静态托管的原生 HTML/JS 单页 Dashboard（Phase 7，非 React；
5 天冲刺内不引入 Vite 构建链），Agent 为无 Key 规则解析（Phase 6），
无 LLM Key 时规则引擎完成核心演示。

```
app/
  models.py   领域模型：Factory/ProductionLine/Material/BomItem/Inventory/
              Supplier/PurchaseOrder/ProductionOrder/Substitute/AuditLog/
              Plan/PlanAction/ExecutionRecord/ExceptionCase/ExceptionEvent/
              AgentRun/AgentToolCall/ClarificationSession/
              ClarificationIdempotency/LLMCallRecord（llm_call_records）
  db.py       引擎与会话（SUPPLYMIND_DATABASE_URL，默认 SQLite）
  seed.py     可复现合成数据集（幂等，固定基准日）
  engine.py   BomEngine（展开/环检测/where-used）+
              ImpactAnalyzer（MRP 净需求/可产数量/延期影响/完整性检查，
              extra_available 做方案可行性模拟，不落库）
  plans.py    方案引擎：替代/调拨/加急/拆分/组合，规则排序（D9/D10）
  workflow.py 审批执行状态机：职责分离/幂等/乐观锁/事务/快照回滚/审计
  agent.py    规则 Agent：自然语言→结构化意图→调用 engine/plans，
              无法解析明确返回不支持+示例，绝不编造数字/不审批执行
  static/index.html  业务界面单页（九模块 ERP 布局，数据走 JSON API）
  main.py     FastAPI 接口层（只调用 engine/plans/workflow/agent，不含业务计算）
tests/        引擎手算 + 方案/工作流 + 加固 + Agent/界面/演示/发布/异常生命周期/
              LLM 3A/3B/3C/3D-A/3D-B（预算/成本核算/审计表）测试
              （本地 331 passed，app 覆盖率 92%，未推 GitHub；
              远程 CI #8 为 3C 的 259 passed，两者不混算）
```

## 数量语义（不可含糊）

- 可用库存 usable = max(0, on_hand - allocated - safety_stock)
- 在途只计 eta <= 订单交期 的 open 采购订单；晚到单独列示不抵扣
- MRP 净需求：半成品净需求才向下展开子件；半成品 net_shortage =
  还需生产量，叶子件 net_shortage = 真实物料缺口（is_leaf 标记区分）
- 可产数量：对净需求可行性做整数二分搜索（单调），不是估算
- BOM 用量含 scrap_rate 报废 allowance；单位必须与物料 canonical unit
  一致，否则抛 DataIntegrityError；BOM 成环抛 CycleError 阻止一切计算

## 方案与审批语义

- 方案生成只读；persist 只写 DRAFT 方案与动作，不动库存/PO/订单
- 调拨量 ≤ 调出厂可用 − 其自身订单净需求；替代料只认 validated，
  且扣除替代料自身订单需求；可行性按共享资源累计校验
- 执行前复核可行性，单事务应用；回滚按快照基线做一致性检查，
  部分消耗/预留被占/交期再变/拆分单被改均拒绝回滚
- Phase 6 Agent 只调用后端工具，不直改数据；唯一可选写操作是显式
  persist_plans=true 时保存 DRAFT 方案，批准/执行/回滚请求一律拒绝

## LLM 3A/3B/3C/3D 边界

`app/llm/` 只做结构化抽取、缺失识别、分支内只读工具建议与指标引用
护栏。不可信文本不进入 system 指令；实体与跨实体关系由数据库校验；
建议采纳/拒绝写入轨迹。无 Key 使用 NullProvider 明确回退。LLM 不计算
数量/成本/交期/风险，不审批、执行、改库存或回滚；真实模型未实测。

3B 澄清：`clarification_sessions` 落库会话，规则层
`guard.missing_slots` 决定缺失与终止（最多 2 轮回答），LLM 只经
`clarification-v1` Prompt 组织提问，护栏失败回退模板；回答重新
抽取、实体校验后合并，用满轮次转人工表单。澄清不创建异常/方案、
不改库存，历史不存原文。

3C Pareto 解释：`app/llm/explanation.py` 只接受服务端候选摘要，
LLM 输出无数字模板与结构化指标引用，`guard.normalize_candidates`
校验候选形状与范围，`validate_generated_explanation` 校验引用、
占位符、推荐/备选覆盖与越权表述，数字由服务端渲染。失败回退
确定性模板并标注 planning-assumptions-v1。决策编排以只读
`llm_pareto_explanation` 轨迹步记录生成/回退；解释 API 从已落库
AgentRun 读取候选，不接受客户端指标。真实模型未实测。

3D-A 会话安全：澄清幂等键绑定内容哈希、version 条件更新乐观锁、
128bit 会话 code、actor 归属一致性（非身份认证）、24h 过期、单进程
限流（非分布式）。3D-B 预算与审计：RuntimeBudget 调用前原子预留、
响应后结算、未知 usage/成本不记零、价格未知时真实 Provider
fail-closed；`llm_call_records` 逐传输尝试持久化（reserved 调用前
提交、审计写失败 fail-closed 不发调用、结算失败显式报错、预算拒绝
attempt_no=0 落库），每日成本上限由审计表同库持久化统计（非分布式
共识），审计不存 API Key/Prompt/用户原文/模型响应。预算并发保证仅
覆盖单进程内共享 RuntimeBudget 实例。审计表三缺陷已修复
（逐尝试独立结算、reserved TTL 恢复、每尝试日上限预检，本地
328，e60a8a2）待负责人验收：验收前不进入重试治理（原始 Provider 内部重试尚未上移治理层、
传输尝试预算尚不能完整统计内部重试、60s 总时限尚未覆盖内部全部
重试与等待）、不推送 GitHub。真实模型未调用；Docker 镜像未实测
（云端无 Docker），容器内无 ortools 时 Pareto 走 legacy 回退并标注，
不宣称一键启动已验证。
