# SupplyMind 架构

模块化单体。FastAPI + SQLAlchemy + SQLite（可换 PostgreSQL）+ NetworkX。
前端为 FastAPI 静态托管的原生 HTML/JS 单页 Dashboard（Phase 7，非 React；
5 天冲刺内不引入 Vite 构建链），Agent 为无 Key 规则解析（Phase 6），
无 LLM Key 时规则引擎完成核心演示。

```
app/
  models.py   领域模型：Factory/ProductionLine/Material/BomItem/Inventory/
              Supplier/PurchaseOrder/ProductionOrder/Substitute/AuditLog
  db.py       引擎与会话（SUPPLYMIND_DATABASE_URL，默认 SQLite）
  seed.py     可复现合成数据集（幂等，固定基准日）
  engine.py   BomEngine（展开/环检测/where-used）+
              ImpactAnalyzer（MRP 净需求/可产数量/延期影响/完整性检查，
              extra_available 做方案可行性模拟，不落库）
  plans.py    方案引擎：替代/调拨/加急/拆分/组合，规则排序（D9/D10）
  workflow.py 审批执行状态机：职责分离/幂等/乐观锁/事务/快照回滚/审计
  agent.py    规则 Agent：自然语言→结构化意图→调用 engine/plans，
              无法解析明确返回不支持+示例，绝不编造数字/不审批执行
  static/index.html  Dashboard 单页（总览/BOM/方案对比/审批/记录，合成数据标注）
  main.py     FastAPI 接口层（只调用 engine/plans/workflow/agent，不含业务计算）
tests/        引擎手算 + 方案/工作流 + 加固 + Agent/Dashboard/演示/发布测试（155，app 覆盖率 95%）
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
