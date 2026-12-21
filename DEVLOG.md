# 开发日志

## 2026-12-21 产品阶段 D-4 最终回归与交付文档(499 passed，未推)
- 新增 tests/test_stage_d4_closed_loop.py 2 项:完整闭环
  API 回归(异常上报幂等→影响→Pareto 决策时间线→方案
  生成同键重放同批→比较字段→校验/提交→职责分离→批准
  →执行库存变化/重放无-op/异 actor 409→审计→回滚精确
  恢复/重放)与驳回空/空白原因 422、回草稿非终态。
  边界含未批准执行、非法回滚、版本冲突 409。
- 全套 499 passed(原 497 保留)、0 failed、0 skipped、
  覆盖率 92%。
- 部署验证:新鲜库实际启动 /health 正常;旧库副本迁移
  自动建 plan_generation_records、原数据行数不变;
  坏数据库路径启动明确报错;密钥仅环境变量、.env/*.db
  已忽略。Docker 本环境无命令未实测;未推送故远程 CI
  未运行本地 499(远程 #8 259 不混算)。
- 视觉证据:本环境 Chromium 被 Hatch 策略拦截,阶段 C/D
  四分辨率四页面加弹窗截图未取得,不以 A/B 旧图冒充;
  截图脚本与待补清单在 proactivity/supplymind-stageD4-20261221/。
- README 更新 V1.0 候选状态、定位、闭环、技术栈、环境
  变量、测试与已验证/未验证边界。

## 2026-12-21 产品阶段 D-3 交互完整性与业务反馈(497 passed，未推)
- 错误统一中文化:formatApiError 处理 422(定位到具体
  字段并翻译校验原因)/403 无权限/409 状态冲突提示
  刷新/404/410/429/5xx 与网络失败,5xx 与网络明确
  操作未确认成功,不再把原始 detail 或状态码抛给用户。
- 区域级加载:render 显示加载条并 aria-busy,失败保留
  当前可读内容;刷新失败保留旧数据且不显示假成功,
  成功提示只在加载与渲染都完成后出现;首屏失败给
  重新加载入口。按钮 busy 沿用 D-2 withBusy。
- 空态下一步:无方案去订单生成、无待处理异常去异常
  管理、无待办等均给入口链接,不再只有暂无数据。
- 表单校验:上报物料/工厂必填、预计影响日期不早于
  业务日期、情况说明必填,BOM 数量大于 0,关闭原因
  必填;错误字段红框聚焦,后端仍为最终校验。BOM
  展开失败保留上次结果。
- 权限预判:审批人与创建人相同时批准按钮提前禁用并
  说明职责分离,关闭异常非经理禁用说明;后端授权
  逻辑未弱化。
- 死代码清理:删除不存在的 REJECTED 状态映射(驳回
  回草稿),审计页不再展示幂等键原文,只显示已记录,
  审计信息仍完整落库。操作人显示姓名角色。
- 规划假设来源:方案页标注成本/交期/风险参数来自
  planning-assumptions-v1 合成估算,不是真实报价或
  发生概率,采购单价取真实采购价;决策延期 14 天
  标注为规划假设非供应商承诺。
- 新增 tests/test_stage_d3_interaction.py 8 项。全套
  497 passed(原 489 保留 + 新增 8)、0 failed、
  0 skipped、覆盖率 92%。未改状态机、审批执行回滚
  语义、MRP/BOM/OR-Tools、3B 治理与 D-1/D-2 机制;
  未进 D-4。独立提交，未推送，停等验收。

## 2026-12-21 产品阶段 D-2 幂等边界修复(489 passed，未推)
- 修复一冲突回查重放:执行/回滚并发同键时唯一键+版本
  条件更新保证副作用只发生一次,输家回滚后有界轮询
  (20x50ms)回查赢家幂等记录并重放持久化结果,不再
  只得 409;不假设冲突后记录立即可读,不捕获冲突后
  重执行业务。记录未出现但方案已达目标态时返回明确
  处理中 409(同键重试),确定性版本冲突不轮询。
- 修复二指纹绑定:execution_records 新增
  request_fingerprint/plan_version,指纹含操作类型、
  plan_id、version、actor 与业务参数摘要;同键异
  actor/异参数 409 且不泄露原结果,重放不绕权限。
  旧记录指纹为空时仅原 actor 可重放。方案生成记录
  新增 exception_case_id 绑定(-1=明确无,空=旧记录
  靠 scope 绑定)。旧库迁移实测:删列模拟旧库后
  init_db 补列、数据与库存不变、旧记录可重放。
- 新增 tests/test_stage_d2_idempotency_fix.py 10 项:
  2/8 线程与双进程并发执行、8 线程并发回滚(副作用
  一次、全员同结果)、异 actor/异版本拒绝、生成绑定
  exception_case_id、API 409 不泄露、旧库迁移、事务
  中断零残留同键重试、处理中响应。两处既有重放测试
  改为携带原参数(指纹语义)。全套 489 passed(原
  479 保留 + 新增 10)、0 failed、0 skipped、覆盖率
  92%。SQLite 线程/双进程实测;PostgreSQL 并发未
  验证。未改 MRP/BOM/OR-Tools、状态机、审批执行
  回滚语义与 3B 治理;未进 D-3。独立提交，未推送，
  停等验收。

## 2026-12-21 产品阶段 D-2 防重复提交与后端幂等(479 passed，未推)
- 三层区分:前端 busy(withBusy 同 key 在途忽略重复触发、
  禁用同 data-busy 按钮并显示处理中)只是第一层;后端幂等
  与版本校验兜底,不以按钮禁用宣称解决重复提交。
- 执行/回滚幂等键改稳定键 ui-{action}-plan{id}-v{version}:
  区分操作类型、方案 ID 与版本,双击/重试/响应丢失重发
  命中后端 ExecutionRecord 重放不重复改库存;执行键不能
  冒充回滚键(后端拒绝)。校验/提交/批准/驳回靠
  expected_version 乐观锁+状态机,重复提交不重复生效。
- 方案生成后端保护(原无):新增 plan_generation_records
  表与 generate_and_persist_idempotent,生成记录与草稿
  同事务提交,唯一键防并发重复(竞态输家回滚草稿重放
  赢家批次);同键同 scope/订单/创建人重放原批次并提示
  未重复生成,同键异 scope/创建人拒绝 422,新键为有意
  新批次。订单与异常两条生成路径均接入;决策运行沿用
  既有 AgentRun 幂等键。前端生成/决策用 intentKey:
  一次意图一键,成功清除、失败保留同键重试。
- 上报沿用 reportKey 后端幂等;异常分析/转换/关闭、
  刷新接入 busy。旧库副本实测新表自动创建、数据不变。
- 新增 tests/test_stage_d2_idempotency.py 7 项。全套
  479 passed(原 472 + 新增 7)、0 failed、0 skipped、
  覆盖率 92%。接口实测连发两次生成只落一批 5 套。
  未改 MRP/BOM/优化算法、审批执行回滚语义与 3B 治理;
  D-3 未做。独立提交，未推送，停等验收。

## 2026-12-21 产品阶段 D-1 高风险确认弹窗(472 passed，未推)
- 批准/驳回/执行/回滚/关闭异常/异常转已解决与回退类转换
  统一确认弹窗:对象、创建人、操作人、状态版本与语义说明;
  执行/回滚展示 plan_to_dict 新增 impact_summary,按当前
  库存/采购 ETA/订单数量实时计算执行与回滚影响,打开弹窗前
  重新拉取方案,提交仍带 expected_version 后端校验。
- 弹窗键盘:打开焦点落取消(驳回落原因框),Esc/点遮罩/取消
  不发请求,Tab 焦点圈定,关闭恢复原焦点。
- 驳回原因前后端必填:空/纯空白前端拦截、后端 422;原因
  写入审计 reject_reason 并在方案历史与草稿行可见;文案明示
  驳回回草稿可修改重提,非终态。批准弹窗展示创建人,同人
  时禁用确认并提示职责分离,后端校验保留。关闭按钮非经理
  禁用并标注,后端 403 保留。
- 新增 tests/test_stage_d1_confirm.py 7 项。全套 472 passed
  (原 465 + 新增 7)、0 failed、0 skipped、覆盖率 92%。
  未改 MRP/BOM/优化算法、审批执行回滚语义与 3B 治理;
  D-2 防重复/幂等未做。独立提交，未推送，停等验收。

## 2026-12-21 产品阶段 C AI 融入业务流程（465 passed，未推）
- 三目标限定交付，不做聊天机器人，确定性计算仍为核心，
  未改 3B 治理、MRP/BOM、优化算法与审批执行回滚语义。
- 自然语言异常录入：上报表单新增一句话描述，调用既有
  /llm/extract-exception 只抽取字段回填确认表单，缺失与
  未校验字段显式提示；抽取不创建异常不改业务数据，用户
  核对修改并点确认提交后才走既有 POST /exceptions。
  无 Key 时明确确定性回退手动填写，不伪造抽取结果。
- Pareto 方案解释：决策面板三栏区分确定性计算数字、
  planning-assumptions-v1 规划假设与模型/模板解释；
  解释经既有 /decision-runs/{code}/pareto-explanation
  生成，候选只取服务端持久化运行，数字服务端渲染。
- 决策过程可读化：新增 app/decision/timeline.py 纯展示
  转换，run_to_dict 输出 timeline，逐步说明做了什么、
  依据、结果，并标注确定性计算/模型辅助/写入草稿；
  原始 JSON Trace 折叠保留供审计核查。
- 新增 tests/test_stage_c_product.py 5 项：抽取草稿不落
  业务记录、确认后才创建、时间线业务语言与类型标注、
  Pareto 运行时间线与模板解释口径、前端三入口。
- 全套 465 passed（原 460 + 新增 5）、0 failed、
  0 skipped、覆盖率 92%。真实服务实测抽取回退与
  Pareto 决策运行时间线 10 步；本机浏览器截图被环境
  策略拦截未验证，JS 语法检查通过。独立提交，未推送，
  停等验收。

## 2026-12-21 阶段 A/B 收尾核查（460 passed，未推）
- 旧库兼容：agent_runs 缺 network_sent_at/recovery_reason/
  recovered_at 三列（2390092 误加到 AgentRun 模型，迁移清单
  只覆盖 llm_call_records），致异常详情、决策运行列表/详情
  500。init_db 迁移清单补 agent_runs，并通用派生所有表缺失
  的可空/带默认列，防未来模型改动再漏。旧库副本实测升级：
  三列补齐、各表行数不变、上述接口恢复 200，不删库不清数据。
- 新增 tests/test_db_migration_old.py 2 项：旧 schema 剥列后
  升级恢复且数据完整、重复 init 幂等；全部模型列可迁移性。
- 视觉证据：1920x1080/1440x900/1366x768/390px 四尺寸 x
  工作台/异常详情/方案比较/审批中心 16 张浏览器截图（真实
  API 数据），无页面横向溢出，390px 导航与表格容器内横滚，
  focus-visible 焦点环存在。截图在
  proactivity/supplymind-stageAB-closeout-20261221/。
- 全套 460 passed（原 458 + 新增 2）、0 failed、0 skipped、
  覆盖率 92%。独立提交，未推送，停等验收，不进阶段 C。

## 2026-12-21 产品阶段 B 信息架构与导航上下文（458 passed，未推）
- 导航九模块分组：总览、计划与物料、异常处置、记录，
  路由与名称不变。每页面包屑、职责说明与下一步提示，
  详情页带对象编号。
- 工作台去重：异常按风险仅前 5 项、交付风险前 5 单、
  采购仅交付风险，均链到对应模块全量页；KPI 与待办保留。
- 处置方案页为全部方案生成比较并加状态筛选；审批中心
  只保留待审批与待执行队列，已执行不再重复列出，
  两页互链说明分工。
- 异常详情加当前阶段与下一步条、概览/影响/决策/方案/
  历史锚点导航。不改后端接口、算法、状态机与治理机制。
- 截图核查工作台、异常列表与详情、方案、审批及 390px。
  本地旧 supplymind.db 缺 agent_runs 新列致详情 500，
  新鲜库验证正常，旧库迁移为已知限制未在本阶段处理。
- 全套 458 passed、0 failed、0 skipped、覆盖率 92%。
  独立提交，未推送，停等验收，不进阶段 C。

## 2026-12-21 产品阶段 A 视觉规范与全局基础组件（458 passed，未推）
- app/static/index.html 建立设计变量：深色侧栏、浅色工作区、
  工业蓝交互色；状态色语义红严重/黄待处理/绿完成/蓝进行中/
  灰终态；间距 4/8/12/16/24，字号 12/13/15/20/28，圆角
  8/5，统一阴影与焦点环。按钮/表单/表格/状态标签/KPI/
  面板/步骤/反馈区全部引用变量，数字右对齐等宽，键盘
  focus-visible，悬停/禁用态统一。异常状态色映射修正：
  待处理黄、分析中蓝。不改导航关系、业务流程、后端接口、
  算法与治理机制，不引新依赖。
- 四分辨率 1920x1080/1440x900/1366x768/390px 改造前后
  截图核查：桌面信息密度与层级清晰，390px 导航横滚、
  KPI 双列、顶栏换行，无严重挤压错乱；表格窄屏横滚为
  阶段 D 处理项。
- 全套 458 passed、0 failed、0 skipped、覆盖率 92%，
  原测试全保留。独立提交，未推送，停等验收，不进阶段 B。

## 2026-12-21 3B-F 四条业务路径最终回归（458 passed，未推）
- 新增 tests/test_llm_paths_3bf.py：extraction
  (extract_exception)、clarification (start_clarification
  extraction+question)、suggestion (run_decision
  _llm_probe_suggestion)、explanation
  (explain_pareto_candidates) 四路径 x 12 场景参数化 48 项，
  真实业务入口 + governed MockProvider + Fake Clock/sleep +
  文件型 SQLite 审计 sink。场景：正常成功、503 重试成功、
  429 rate_limited 有界重试且 Retry-After 不截短、429
  exhausted 不重试、400 不重试、timeout unknown 预留保留、
  预算不足网络前拒绝 (attempt_no=0 rejected/token_limit)、
  deadline 耗尽阻止发送 (total_timeout)、迟到成功结算但
  不交业务、审计结算失败停重试 (reserved+network_sent)、
  多内部调用共享 deadline (timeout 15->5)、Schema Repair
  不重置期限 (15->2, repair 标记)。suggestion 路径无
  schema-repair 循环为既有设计：非法建议确定性回退、
  单次传输，如实断言不伪造 repair。
- 每场景断言传输次数=审计行、逐 attempt 状态/结算、
  network_sent、确定性回退 (llm_used/adopted=False)。
  未改任何业务/治理代码，无缺陷需修。
- 全套 458 passed、0 failed、0 skipped、覆盖率 92%，
  原 410 保留。独立提交，未推送，停等最终验收，
  不进 3B-G。真实 LLM/PostgreSQL 并发/Docker 未验证。

## 2026-12-21 3B-E 60秒总期限闭环（410 passed，未推）
- 复用 RuntimeBudget 单一起点：同一 provider/budget 内 transport
  retry、schema repair（新 logical call）、clarification
  extraction+question、decision suggestion+explanation 共用
  deadline，不重置；独立 provider_from_env 为独立业务操作。
- 每 attempt 发送前（含 mark_network_sent 后）复检 remaining，
  timeout_s 精确 min(request_timeout_s, remaining_s)，取消
  0.001 下限放大；超期不发送。attempt1 未发送 release 落审计，
  attempt>=2 未发送行留 TTL，前序已发送预留不释放。
- Retry-After/退避 >= remaining 既有终态保留；sleep overshoot
  后 reserve_attempt 拒绝 total_timeout 且 rejection_reason 落库。
- 迟到成功按实际 usage 结算 success 审计，但不交业务使用，
  抛 BudgetExceeded(total_timeout) 走确定性回退；timeout/network
  outcome_unknown 预留保留，不重复结算、不额外 attempt 行。
- 新增 tests/test_llm_deadline_3be.py 14 项 Fake Clock/sleep；
  全套 410 passed、0 failed、0 skipped、覆盖率 92%，原 396
  保留。独立提交，未推送，停等验收，不进 3B-F。真实 LLM/
  PostgreSQL 并发/Docker 未验证；同步 provider 无法抢占，
  不接受 timeout_s 的裸 provider 只能迟到丢弃。

## 2026-12-21 3B-D 补充：中途拒绝原因持久化（396 passed，未推）
- 中途 BudgetExceeded 的 rejection_reason 复用既有列持久化到
  逻辑调用最后一次已结算 attempt 行（audit.py
  record_logical_rejection 条件更新，仅改该列）：不建虚假
  attempt 行，前序 attempt 结算/预留不变，重启后可读；
  同因幂等、异因不覆盖、失败显式抛 AuditPersistenceError。
  delay 超期限等同路径拒绝原因一并落库。
- LLMUnavailable attempt>=2 逻辑停留 reserved 仍为已知限制，
  恢复机制不释放前序已发送预留（未扩大状态机）。
- 新增重启重开 DB 验证测试并强化中途终态 DB 断言；
  396 passed、0 failed、0 skipped、覆盖率 92%，原 395 保留。
  独立提交，未推送，停等验收，不进 3B-E。

## 2026-12-21 3B-D 统一重试治理（395 passed，未推）
- BudgetedProvider 成为唯一传输重试机制（Provider 保持单次）：
  max_retries_per_logical_call=2 即单逻辑调用最多 3 次 HTTP，
  env 可配、0 关闭；退避指数+full jitter，Retry-After 取大
  不截短，delay>=remaining 不睡不预留抛原始错误。
- 判定只看结构化字段：429 exhausted 不重试、rate_limited/
  unknown 有界重试（unknown 记录无法识别限流语义日志，无
  Prompt/Key）；408/500/502/503/504、timeout/network 重试；
  400/401/403/501 及未列状态不重试。每次传输独立预检/原子
  预留/审计行/结算，传输数=审计行数=预留次数。
- 中途 BudgetExceeded：前序结算保留、无新行无新请求、预留
  不释放、逻辑终态 error、抛 BudgetExceeded。mark_sent 失败
  方案 A：抛错停重试、未发送行 TTL 释放。LLMUnavailable
  attempt>=2 同构：不 release、不误标，行留 TTL 转 unknown。
  审计结算失败不重试。reserved_tokens 为单 attempt 预留额，
  逻辑 settled_tokens 为逐 attempt 之和（审计行各记本行）。
- 新增 31 项 Fake Transport/Clock 测试（395 passed、0 failed、
  0 skipped、覆盖率 92%）；既有单失败用例显式关重试，断言
  未弱化。独立提交，未推送，停等验收，不进 3B-E。真实 LLM
  未调用，PostgreSQL 并发/Docker 未验证，限制保留。

## 2026-12-21 3B-C 第一步 Provider 单次传输化（364 passed，未推）
- OpenAICompatibleProvider 删除 max_retries/sleep 与内部循环，
  每次调用恰一次 HTTP；只做请求构造、单次传输、响应解析和
  错误分类，不引入任何重试机制，治理层预算/期限逻辑未改。
- LLMError 结构化字段 http_status/retry_after_s/error_kind/
  quota_status；错误响应体最多读 16KB，仅 allow-list
  code/type/status 分类 quota，原文不保存；429 本身不判
  quota exhausted。Retry-After 支持秒数与注入 now 的
  HTTP-date，负值归零、非法 None。
- TimeoutError/socket timeout/URLError(reason=timeout)/
  ETIMEDOUT 映射 PROVIDER_TIMEOUT，普通 URLError 仍 network；
  BudgetedProvider 联动证明 outcome_unknown 且预留不释放。
- 新增 tests/test_llm_retry_governance.py 31 项 Fake Transport：
  六类单次传输、分类、16KB、quota、503 审计/预算/结算/
  预留完整状态。全套 364 passed、0 skipped、覆盖率 92%。
- 独立提交，未推送，停等验收，不进第二步统一重试治理。

## 2026-12-21 审计表验收前核查：启动恢复接线（331 passed，未推）
- app/main.py 启动（init_db 后、seed 前）调用
  app/llm/audit.py:startup_audit_recovery，一次幂等扫描，
  TTL 默认 300s（SUPPLYMIND_LLM_RESERVED_TTL_S 可调）；未发出
  released、已发出 unknown 保留预留成本；失败只告警不阻断
  启动，行保持 reserved 继续计日上限。无定时任务/外部系统。
- 新增 3 项：仅扫过期行、4 线程并发启动扫描单次转换、
  失败非致命且保守占用。全套 331 passed、0 skipped、92%。
- 不进重试治理，不推送，停在审计表阶段等正式验收。

## 2026-12-21 12:04 定时轮文档口径同步（328 passed 复跑确认）
- 仓库真实状态已超前定时任务正文基线：本地 HEAD 2390092 审计表
  三缺陷修复、328 passed/覆盖率 92% 未推，远程 CI #8 259 不混算；
  Space supplymind 仍停在 319 已暂停/三项必修待批准口径。
- 同步 README/TASK_BOARD/PROJECT_PLAN/BLOCKERS/DECISIONS/
  ARCHITECTURE/DEMO/LLM_STAGE3_DESIGN 当前口径 319→328（历史
  阶段数字保留）；全套复跑 328 passed。并行轮次正做启动恢复
  接线（未提交代码改动），本轮不触碰、不进重试治理、不推送；
  Space 待并行提交落地后按最终数字同步，避免中间口径。

## 2026-12-21 审计表三缺陷修复（328 passed，未推）
- 多尝试独立结算：settle_attempt_error + _finish_audit 逐尝试
  结算，未显式结算的被取代尝试记 error/unknown、usage 与成本
  NULL 不复制末次 usage；finish_attempt 条件 UPDATE 幂等。
- reserved TTL 恢复 recover_stale_reserved：mark_sent 区分未发出
  （released）与已发出（unknown，保留预留成本计日上限），
  恢复原因/时间落库，重复运行与结算竞态仅一次状态转换。
- reserve_attempt 每尝试独立预检：期限/尝试/Token/单次成本/
  持久化日上限原子预留，拒绝在网络前且不建尝试行。
- 新增 tests/test_llm_audit_hardening.py 9 项（文件 SQLite 独立
  连接并发、故障注入、旧表加列迁移）；全套 328 passed、
  0 skipped、覆盖率 92%。独立提交，未推送，未进重试治理。

## 2026-12-20 08:04 定时轮文档口径核查（319 passed 复跑确认）
- 核对仓库与 Space supplymind 一致：本地 HEAD 60ac777（审计表
  774557b 之上仅文档同步）、319 passed/覆盖率 92% 未推，远程
  CI #8 259（8f8d9d2），能力时间轴含 309 成本核算与 319 审计表，
  重试治理 blocked 待审计表验收，Docker 未实测（本环境无 docker），
  真实 LLM 未调用。Space 总览无变化，不重复写入。
- 全仓文档口径扫描无虚假宣称（Docker 已验证/真实模型已调用/
  319 已推均无命中）；各文档当前数字统一为本地 319 未推/远程
  CI #8 259 不混算。唯一缺口：README 截图区未标注异常详情图
  为 SM-015 前旧版，补注待有浏览器环境重截。仅文档，未改
  业务代码与测试，未进入重试治理，未推送。
- 全套 pytest 复跑 319 passed。Docker 实测条件不变（云端无
  Docker，生产 requirements 无 ortools、容器内 Pareto 走回退
  已如实标注）。

## 2026-12-20 06:04 定时轮文档口径核查（319 passed 复跑确认）
- 核对仓库与 Space supplymind 一致：本地 HEAD b7b71df（审计表
  774557b 之上仅文档同步）、319 passed/覆盖率 92% 未推，远程
  CI #8 259（8f8d9d2），能力时间轴含 309 成本核算与 319 审计表，
  重试治理 blocked 待审计表验收，Docker 未实测（本环境无 docker），
  真实 LLM 未调用。Space 总览无变化，不重复写入。
- 修正过期口径：docs/LLM_STAGE3_DESIGN.md 头部仍停在设计时基线
  a18ab10/205 未推送、远程 ce92e1d/187，易误读为当前状态；标注
  为历史基线并补当前状态（3A/3B/3C 远程 CI #8 259，3D-A 274/
  预算 291/成本 309/审计表 319 本地未推，待验收后才进重试治理）。
  仅文档，未改业务代码与测试，未进入重试治理，未推送。
- 全套 pytest 复跑 319 passed。异常详情截图仍旧版，待有浏览器
  环境重截；Docker 实测条件不变（云端无 Docker）。

## 2026-12-20 04:04 定时轮文档口径核查（319 passed 复跑确认）
- 核对仓库与 Space supplymind 一致：本地 HEAD 3075ad5（审计表
  774557b 之上仅文档同步）、319 passed/覆盖率 92% 未推，远程
  CI #8 259（8f8d9d2），能力时间轴含 309 成本核算与 319 审计表，
  重试治理 blocked 待审计表验收，Docker 未实测（本环境无 docker），
  真实 LLM 未调用。Space 总览无变化，不重复写入。
- 修正过期口径：DECISIONS.md 停在 D14（Phase 6 时期），D7
  「OR-Tools 暂缓」已被阶段二取代；补 D15-D20 登记阶段一编排、
  阶段二 Pareto、阶段三 LLM 边界、3D-A 会话安全、3D-B 预算/成本/
  审计治理与当前基线/重试治理遗留。仅文档，未改业务代码与测试，
  未进入重试治理，未推送。

## 2026-12-20 02:04 定时轮文档口径核查（319 passed 复跑确认）
- 核对仓库与 Space supplymind 一致：本地 HEAD 6f5a322（审计表
  774557b 之上仅文档同步）、319 passed/覆盖率 92% 未推，远程
  CI #8 259（8f8d9d2），能力时间轴含 309 成本核算与 319 审计表，
  重试治理 blocked 待审计表验收，Docker 未实测，真实 LLM 未调用。
  Space 无变化，不重复写入。
- 修正过期口径：PROJECT_PLAN 187/93% 与 Phase 6 口径、README 尾部
  「3D 未实施」并补 3D 会话安全/预算/成本/审计一节、docs/DEMO.md
  187 与 CI 未实测表述、TASK_BOARD SM-013 行，统一为本地 319 未推/
  远程 CI #8 259 不混算。仅文档，未改业务代码与测试，未进入
  重试治理，未推送。

## 2026-12-20 01:04 定时轮文档口径核查（319 passed 复跑确认）
- 核对仓库与 Space supplymind 一致：本地 HEAD 5c464e9（审计表
  774557b 之上仅文档同步）、319 passed/覆盖率 92% 未推，远程
  CI #8 259（8f8d9d2），能力时间轴含 309 成本核算与 319 审计表，
  重试治理任务 blocked 待审计表验收，Docker 未实测，真实 LLM
  未调用。Space 无变化，不重复写入。
- 修正过期口径：docs/ARCHITECTURE.md 仍停在 259/3C，更新为
  319/3D-A/3D-B（模型清单补 Plan/异常/Agent/澄清/审计表，新增
  3D 会话安全与预算审计边界、重试治理遗留、Docker/ortools 回退
  标注）。仅文档，未改业务代码与测试，未进入重试治理，未推送。
- 全套 pytest 复跑 319 passed。

## 2026-12-20 定时轮文档口径核查（319 passed 复跑确认）
- 核对仓库与 Space：本地 HEAD 774557b、319 passed/覆盖率 92% 未推，
  远程 CI #8 259（8f8d9d2），Docker 未实测，真实 LLM 未调用，
  审计表待验收、未进入重试治理、未推送。
- 修正过期口径：TASK_BOARD SM-020 改为已推远程 CI #8、阻塞段与
  BLOCKERS 改为远程至 3C/本地 319 未推（本地远程不混算）。
- 全套 pytest 复跑 319 passed。仅文档，未改业务代码与测试。

## 2026-12-19 SM-026 阶段三 3D-B 审计表（319 passed，覆盖率 92%）
- 新增 llm_call_records 表与 app/llm/audit.py：逐传输尝试一行，
  runtime_run_id/logical_call_id/attempt_no/operation 关联；
  reserved 行在网络调用前提交，审计写失败 fail-closed（不发
  模型调用）；结算更新失败抛 AuditPersistenceError 不伪装成功，
  行保持 reserved 可追溯且预留成本继续计入日上限；预算拒绝
  以 attempt_no=0 落库，拒绝记录写失败时内存标记
  rejection_unrecorded 不静默。
- 每日成本上限持久化：按 UTC 日+货币汇总审计表
  reserved/success/error 行 coalesce(estimated,reserved)，
  检查与预留插入同写事务；跨重启、同库多进程共享，非分布
  式共识。无审计 sink 时保留单进程 DailyCostLedger 回退。
- 接线：provider_from_env(session_factory) 注入 sink；抽取/
  澄清/决策建议/Pareto 解释真实路径均传工厂，审计独立
  session 提交，不提交/回滚业务状态。不存 Key、Prompt、
  用户原文、模型响应；未知成本 NULL 不记零。
- 原 309 项保留，新增 10 项 Mock/Fake 测试（成功/错误/拒绝
  落库、无敏感文本、日上限跨预算持久化、双线程并发日上限
  一胜一拒、审计失败 fail-closed、结算失败显式、第二尝试行、
  工厂接线、旧库建表）。真实模型未调用，未推 GitHub。

## 2026-12-19 SM-025 阶段三 3D-B-B Token 与成本核算（309 passed，覆盖率 92%）
- 新增 app/llm/usage.py：Usage 规范化（prompt/completion 与
  input/output 两种命名、cached 别名、total 缺失推导、不一致
  重算并标记、畸形/单边降级 unavailable 不记零）、PricingConfig
  （pricing_version/单货币校验/混币拒绝/负价拒绝，经
  SUPPLYMIND_LLM_PRICING_CONFIG 内联 JSON 或文件注入，代码不写死
  价格）、CostEstimator（Decimal、unit_tokens 单位明确、cached
  计价与 fallback 标记、未知模型/usage 成本 None 不记零）。
- budget.py 接入：调用前按估算输入+最大输出预留成本，单次成本
  上限与每日成本上限（单进程 DailyCostLedger，UTC 日+货币，
  跨运行共享、过期日清理）均在网络前检查；响应后按实际 usage
  结算差额并保存价格版本/单价快照/货币/usage 来源，未知 usage
  保留预留且成本记未知；成本上限开启但价格未知时真实 Provider
  fail-closed 拒绝（pricing_unknown），Mock 仅豁免真实成本限制，
  仍受调用/Token/隔离/审计记录约束，其 usage 改为非零估算标记。
- 明确边界：预算并发保证仅覆盖单进程内共享 RuntimeBudget 实例，
  日账本同为单进程；不宣称跨进程/分布式预算控制，多实例为
  每实例上限。估算成本不是真实账单。
- 3D-B-C 遗留项登记：原始 Provider 内部重试未上移、传输尝试
  预算不能完整统计内部重试、60s 总时限未覆盖内部全部重试与
  等待；统一治理后重新验证实际传输次数/总时限/预算结算。
- 原 291 项保留，新增 18 项 Mock/Fake 测试，真实模型未调用，
  未改重试机制/前端/Docker，未推 GitHub，等待验收。

## 2026-12-19 SM-024 阶段三 3D-B-A LLM 运行预算框架（291 passed，覆盖率 92%）
- 新增 app/llm/budget.py：BudgetPolicy（默认逻辑 4/传输尝试 12/
  修复 1/Token 预留 60000/单次输出 1024/总时限 60s，成本与日
  上限默认关闭，全部可经 SUPPLYMIND_LLM_* 配置并校验）、
  RuntimeBudget（单业务运行生命周期、线程锁原子预留、调用前
  检查、响应后按 usage 结算、未知 usage 全额结算不记零、超时
  outcome_unknown 不释放、未发出请求才释放、关联 ID
  runtime_run_id/logical_call_id/operation/attempt 供后续审计表
  持久化）、BudgetedProvider 装饰器（预算拒绝抛 BUDGET_EXCEEDED
  与 Provider 错误区分，走现有确定性回退）。
- 接入：provider_from_env 有 Key 时返回预算包装（无 Key 仍
  NullProvider）；决策建议与 Pareto 解释共用同一 provider 即
  共享预算，澄清每次回答操作新建预算、会话累计只统计；抽取/
  解释修复调用传 repair 标记单独计数；max_output_tokens 与剩余
  时限 timeout 实际下发 Provider（OpenAI 兼容请求体 max_tokens）。
- 未做：成本核算、传输重试上移、审计表、前端、Docker（后续
  子阶段）。原 274 项保留，新增 17 项 Mock/Fake/假时钟测试，
  真实模型未调用。

## 2026-12-19 SM-023 阶段三 3D-A 补充修订（274 passed，覆盖率 92%）
- 限流器内存清理：allow() 内至多每窗口一次周期清扫，删除命中
  全部过期的 key，活跃 key 的滑动窗口历史与阈值不变；保持线程
  安全与可注入时钟，不引入外部依赖。新增 tracked_keys 观测属性
  与过期清扫/churn 有界测试。
- 幂等并发正式测试：文件型临时 SQLite、独立连接、屏障 Provider
  制造确定性竞争（无随机 sleep）。同键同内容双线程均成功、结果
  完全一致、只消耗一轮、一条幂等记录、无意外 409；同键不同
  内容一成功一 409、只消耗一轮、一条记录。现有实现无竞争问题，
  未改澄清服务。未改 LLM 预算、前端、Docker；真实模型未调用；
  未推 GitHub，等待验收后再进 3D-B。

## 2026-12-19 SM-022 阶段三 3D-A 会话安全（271 passed，覆盖率 92%）
- 幂等键与内容哈希绑定：同键同内容重放首次结果不耗轮（含终态），
  同键不同内容 409；幂等记录与会话更新同事务原子提交。
- version 乐观锁条件更新，并发失败 409 不自动合并；抽取/提问在
  写事务外完成，不持 SQLite 写锁等 LLM；文件型 SQLite 真并发测试。
- 会话 code 改 secrets.token_hex(16) 128bit；actor 归属一致性校验
  （非身份认证，无登录系统，不宣称用户鉴权）；24h 过期 410；
  三接口单进程滑动窗口限流 429（非分布式防护）。
- init_db 迁移扩展 clarification_sessions 三列，旧库升级/旧数据
  保留/重复初始化有测试。未改 LLM 预算、前端、Docker；OR-Tools
  进生产依赖的决策留 3D-D。真实模型未调用；未推 GitHub。

## 2026-12-19 SM-020 阶段三 3C Pareto 解释生成（259 passed，覆盖率 92%）
- LLM 只写无数字模板与结构化指标引用，服务端校验并渲染真实候选
  数字；非法/注入/越权输出一次修复仍失败则整段回退确定性模板。
- 决策运行显式请求解释时写入只读轨迹；解释 API 只读取已落库
  Pareto 候选，客户端不能提交指标，优化器回退不冒充 Pareto。
- 无 Key 模板回退，真实模型未调用；3C 未推 GitHub，3D 未实施。

## 2026-12-19 3B 会话审查三问题登记 3D（仅文档）
- 登记 SM-021（3D 硬化 backlog）：3D-1 重复提交幂等保护、
  3D-2 并发回答乐观锁/版本条件更新、3D-3 会话 code 鉴权与限流。
  见 TASK_BOARD 与 docs/LLM_STAGE3_DESIGN.md 第 12 节。
- 本次只改文档，未改业务代码，不扩大本阶段范围，不阻塞 3C。

## 2026-12-19 SM-019 阶段三 3B 多轮澄清（237 passed，覆盖率 93%）
- 规则层算必需槽位与终止，LLM 只组织提问；最多 2 轮回答，用满转
  人工表单。会话落库，历史只存哈希；坏提问/注入回退模板。
- 无 Key 模板提问 + 确切编码/延期确定性补充可完成；真实模型未调用。
- 阶段二+3A 已推 GitHub（远程 a7af38b，CI #6 224/0 skipped）；3B 未推。

## 2026-12-19 SM-018 阶段三 3A LLM 增强层（224 passed，覆盖率 92%）
- 设计补入工具建议真实作用/采纳拒绝轨迹、Prompt Injection 防护、Pareto
  结构化指标引用，见 docs/LLM_STAGE3_DESIGN.md。
- app/llm/ Provider/Mock/Null/OpenAI-compatible、结构化抽取、实体校验、
  缺失识别；无 Key 明确回退，真实模型未调用、未宣称实测。
- 有效建议可改变探查顺序，越权建议拒绝；MRP/OR-Tools/审批执行权限未改。

## 2026-12-19 SM-017 阶段二多目标优化（205 passed，覆盖率 93%）
- 2A 4f1f0aa、2B bec4b9b、2C 92e9395 分阶段提交；2D 硬化与文档。
- OR-Tools 9.15 实测 SCIP/CBC 可用；缺失时回退固定策略已测。
- Docker 本环境仍无 docker 命令，镜像未实测，不宣称一键启动。


## 2026-12-19 22:04 定时轮：状态核对 + Space 同步（187 passed，93%）
- 核对：本地已推进至 SM-016（7dc1275，187 测试），远超定时任务正文
  的 149/SM-013 基线，未重复已完成项；工作区干净，无 git remote，
  未推 GitHub（等负责人确认）。
- 复跑全套 pytest --cov=app：187 passed，覆盖率 93%（2225 语句、
  150 未覆盖）；scripts/demo.py 闭环确认（200→140、延期 14 天→64、
  组合→200、执行幂等、回滚精确恢复）。
- 修正文档滞后口径：TEST_REPORT 最近运行/语句数/组成（原写 SM-015、
  1713 语句）并补 SM-015/016 覆盖说明；TASK_BOARD SM-013 行
  159→187 测试、覆盖率 94%→93%，标注异常详情截图为 SM-015 前版本
  待重截（本环境无浏览器二进制，未冒充新图）。
- Space supplymind 同步至真实状态：交付 2026-12-24、Phase 1-7 完成、
  SM-014/015/016 完成、187 测试/93%、SM-013 仅剩 Docker 实测与
  截图重截、未推 GitHub。Docker 仍阻塞，未宣称一键启动已验证。

## 2026-12-19 SM-016 决策 Agent 阶段一（187 passed，覆盖率 93%）
- app/decision/：context/playbooks/tools/orchestrator/trace/schemas。
  动态分支：延期可吸收提前终止、替代全覆盖跳过深探查、替代不可用
  转调拨/加急、资源全不可用明示不可完全恢复、设备/质量/运输暂不支持。
- 探查一致性：probe_* 复用原计算产出 ProbeContext，generate 只用
  探查动作组装候选，未探查/不可用策略不生成，指纹校验防过期。
- 状态隔离：AgentRun 完成/失败/不可行不改变 ExceptionCase 生命周期。
- 可重现：快照哈希+Playbook/工具版本+策略参数；replay-check 只校验
  哈希与数据漂移，不重跑工具不重复写入。
- 能力口径：动态编排+工具调用+结果反馈+可追溯；固定策略候选，
  无自主策略搜索/多目标优化/LLM。未推 GitHub。

## 2026-12-19 SM-015 人工异常上报与生命周期（173 passed，覆盖率 94%）
- 新增 exception_cases/exception_events 两表与 app/exception_cases.py：
  系统自动检测异常落库同步，与人工上报共用五状态生命周期
  待处理→分析中→处置中→已解决→已关闭，状态变化全部写历史与审计。
- 人工上报含类型/物料/工厂/风险/预计影响日期/情况说明/关联订单，
  幂等键防重复提交；关闭须供应链经理填写原因；系统异常不能手动
  标记解决或直接关闭，条件消除后重算自动解决、再现自动重开。
- 人工异常关联订单可进影响分析→方案生成→审批→执行闭环；已执行
  方案恢复可产数量后异常自动已解决，回滚后自动重开为处置中。
- 界面：异常管理上报表单、来源/状态筛选、来源标签，详情页状态
  操作、关闭原因、处理历史。新增 tests/test_exceptions.py 14 条。
- 未推 GitHub（等负责人确认）。

## 2026-12-19 SM-014 前端产品化改造（159 passed，覆盖率 94%）
- 业务界面重写为 ERP 风格：深色左侧导航九模块，顶栏工厂筛选/当前
  用户/业务日期；工作台含五项指标、待处理异常、生产交付风险、采购
  交付跟踪、待办事项；异常详情含七步流程、影响分析表、方案对比与
  审批执行回滚；BOM 管理支持产品/数量/工厂、树展开折叠、单位用量/
  损耗率/毛需求/可用库存/净需求/依赖路径。
- 删除业务界面全部开发者说明与宣传文案（合成数据/无 Key/前端形态/
  Agent 提问等只保留在 README 与开发文档），标题按钮指标不用全角括号
  补充，动作明细改为业务语言（替代物料/跨工厂调拨/采购加急/拆分交付）。
- 后端新增只读聚合接口 /workbench /production-orders /materials
  /purchase-orders /exceptions /bom/{code}/tree，异常由订单叶子缺口、
  采购到货晚于订单交期、未验证替代料真实派生；方案接口补订单/工厂/
  物料名称字段。核心计算与审批逻辑未改。
- 测试 159 passed（界面测试 6→9），app 覆盖率 94%（1389 语句）。
  浏览器实测完整流程生成 5 套方案→校验→提交→切换经理批准→执行→
  回滚→审计记录，无控制台错误；重截工作台/异常详情/BOM/处置方案。
- 未推 GitHub（等负责人确认）。

## 2026-12-19 SM-013 Dashboard 截图纳入（156 passed）
- 发现 screenshots/dashboard-home.png（1440x1000）与
  dashboard-full.png（1440x1824）已于 21:00 生成但未提交、
  文档仍写截图阻塞；逐图核实为真实运行页面：页眉合成演示数据/
  非 React 标注、WO-2027-001 200/140、组合方案 140→200 成本
  13352.34 与引擎/demo 一致，执行/回滚记录截图时为空（如实）。
- README 新增截图区引用两图；新增守卫测试（PNG 签名/尺寸/体积/
  README 引用）总计 156 passed，app 代码未动、覆盖率沿用 95%。
- 清理过期口径：TASK_BOARD/BLOCKERS/TEST_REPORT/PROJECT_PLAN/
  DEMO/ARCHITECTURE 的截图阻塞表述改为已完成；SM-013 剩余仅
  Docker 实测（云端无 Docker，未宣称一键启动已验证）与 GitHub
  发布等负责人确认。未推 GitHub。

## 2026-12-19 SM-013 覆盖率实测 + 发布口径守卫（155 passed，95%）
- 核对：Space supplymind 已同步真实状态（交付 2026-12-24、Phase 1-7
  完成、SM-013 阻塞、未推 GitHub），演示脚本/README 发布版/DEMO.md
  已完成，本轮不重复；复跑 pytest 152 + demo.py 闭环确认无误。
- 增量：装 pytest-cov 并写入 requirements-dev.txt，实测 app 覆盖率
  95%（1264 语句、69 未覆盖，agent 88% 最低）；新增 3 个静态守卫
  测试——compose 与 app 环境变量/端口契约、CI 全套测试配置、README
  发布口径（合成数据/非 React/镜像未实测/LLM 不算库存）。总计 155。
- 文档口径 152→155 同步 README/TEST_REPORT/TASK_BOARD/PROJECT_PLAN/
  ARCHITECTURE/DEMO；BLOCKERS 补截图阻塞。Docker/截图仍阻塞
  （云端无 Docker/无头浏览器），未宣称一键启动已验证。未推 GitHub。

## 2026-12-19 SM-013 演示/发布清单（152 passed 复跑确认）
- 核对：Space supplymind 已同步真实状态（交付 2026-12-24、Phase 1-7
  完成、152 测试、SM-013 阻塞、未推 GitHub），本轮不重复同步。
- 新增 docs/DEMO.md：5 分钟演示路径（pytest/demo.py 期望输出/
  Dashboard 点击路径/Agent 示例问法）与发布前待验证清单
  （Docker 实测、截图、GitHub CI 的具体步骤与改口径条件）。
- 截图尝试：本环境无浏览器二进制，试装 Playwright 后
  `playwright install chromium` 下载失败，已卸载，截图仍阻塞，
  未用静态图冒充。Docker 仍无，未宣称一键启动已验证。
- 口径修正：ARCHITECTURE 测试数 149→152，TEST_REPORT 最近运行
  标注更新，README 文档清单加 DEMO.md。未推 GitHub。

## 2026-12-19 SM-013 发布就绪部分（152 passed）
- 并行轮已提交 SM-011/012（149 测试，612c96c）；本轮复跑确认后接
  SM-013 可做部分，不重复认领。
- scripts/demo.py：内存库端到端闭环（影响 200→140、延期 14 天→64、
  Agent 无 Key 回答、5 候选方案、职责分离审批、执行幂等重放、
  回滚后库存与执行前快照精确一致），不改演示库。
- Dockerfile 加非 root 用户与 /health 健康检查，新增 .dockerignore；
  tests/test_demo_and_release.py +3（演示数字 + Docker 静态断言，
  明确标注静态、未实测 build）。总计 152 passed。
- 仍阻塞：Docker 镜像实测（云端无 Docker）、Dashboard 截图
  （无无头浏览器）、GitHub 发布（等负责人确认）。未推 GitHub。

## 2026-12-19 SM-011/012 Agent + Dashboard（149 passed）
- 先认领提交 5819868（SM-011/012 标进行中），防 20:04 定时轮重复选。
- SM-011 app/agent.py：无 Key 规则解析，6 类意图（供应商延期/订单
  缺口可产/生成处置方案/BOM 展开/异常总览/数据完整性）；物料别名、
  城市→订单、阿拉伯+中文数字天数/周；数字全部调用 engine/plans
  （延期14天 140→64、上海缺口电芯 46296+域控制器 5、组合方案
  140→200 均与引擎直算一致并有等值断言）；默认订单/“电芯=M001”
  等假设在 assumptions 明示；无法解析/缺槽位返回 unsupported/
  needs_clarification+示例，“半个月”不假设天数；批准/执行/回滚/
  改库存请求拒绝。端点 POST /agent/ask、GET /agent/capabilities。
  默认方案预览不落库，persist_plans=true 才存 DRAFT。
- SM-012 Dashboard：app/static/index.html，FastAPI 静态托管原生
  HTML/JS 单页（无 CDN/无构建链，页面与 README 明示非 React，
  DECISIONS D13）；异常总览 KPI+订单表、BOM 多级依赖、方案对比+
  审批按钮（职责分离提示、幂等键、乐观锁 version）、执行/回滚
  记录（新增 GET /executions）与审计日志、Agent 提问框；合成数据
  页眉明示。实测：uvicorn 起服务 curl /dashboard 200，生成→校验→
  提交→批准（换人）→执行→回滚全流程 200，executions/audit 有记录。
- 口径修正：PROJECT_PLAN 30天→5天冲刺（2026-12-19 启动、目标
  2026-12-24），README/ARCHITECTURE/DECISIONS 同步 Phase 6/7 与
  149 测试。新增 Agent 33 + Dashboard 6 测试，总计 149 passed。
- SM-013 仍阻塞：本环境无 Docker（which docker 无），镜像未实测。
- 未推 GitHub（等负责人确认）。

## 2026-12-19 SM-010 测试加固（110 passed）
- 并行冲突处理：本轮原选 SM-008 并写了另一套 app/planner.py，期间另一轮
  已提交 Day 3-4（app/plans.py + app/workflow.py，51 tests）。二选一保留
  已提交实现，删除未提交的 planner.py 并还原其 main.py 改动，避免双引擎。
- 转做下一最高优先级 SM-010：审计 Phase 4/5 后修复 5 处问题——幂等重放
  回滚后仍报 EXECUTED（改为报当前状态）；回滚一致性改用快照基线
  （allocated_before/dst_on_hand_before/拆分数量，部分消耗也拒绝）；
  可行性校验按共享资源累计（多动作不得联合超额预留/调拨/加急）；
  替代料可用量扣除替代料自身订单需求；audit-logs 负 limit 不再等于
  全量、空 actor/created_by/idempotency_key 在 API 层 422。
- 新增 tests/test_hardening.py + test_api_hardening.py 共 59 例：
  引擎异常数据、方案成本手算、状态机守卫、累计校验、回滚基线、
  双会话乐观锁冲突、API 校验。总计 110 passed。
- 未推 GitHub（等负责人确认）。

## 2026-12-19 Day 3-4（5 天冲刺）
- Day 3 方案引擎 app/plans.py：合法替代料（仅 validated、按可用量/ratio
  封顶）、跨厂调拨（调出厂富余=可用-本厂订单净需求，保护调出厂）、
  采购加急（晚到 PO 提前至交期）、拆分交付、替代+调拨组合；每套方案
  用 engine.extra_available 跑 MRP 模拟验证可产数，成本用 PO 真实单价+
  显式规划假设，排序规则 70%满足率+20%成本+10%风险。
  上海单：组合 140->200 全覆盖（成本 13352），调拨 194，加急 195
  （M400 仍缺 5，诚实报告），替代 163，拆分 140+60 延期 12 天。
- Day 4 审批执行 app/workflow.py：状态机六态、审批人与创建人职责分离、
  执行/回滚幂等键（重放不重复应用）、乐观锁 version 条件更新、执行前
  复核可行性、单事务应用（调拨移库存/替代预留 allocated/加急改 ETA/
  拆分建子订单）、快照补偿回滚+一致性检查（库存被消耗则拒绝回滚）、
  全程审计日志。新增 plans/plan_actions/execution_records 三表。
- API 新增 10 端点：plans/generate、plans 列表/详情、validate/submit/
  approve/reject/execute/rollback、audit-logs。冲突 409、业务拒绝 422。
- 测试 51 passed（原 19 + 方案 11 + 工作流 16 + API 5）。
- 注意：定时轮曾并行写 app/planner.py（另一套方案引擎，未提交、未纳入
  本次提交），需与本实现二选一，避免双引擎。
- 未推 GitHub（等负责人确认）。

## 2026-12-19 Phase 1-3
- 环境：Python 3.12.3、Node 24、git 2.43；云端无 Docker（记录未验证）。
- 建项目骨架、依赖 venv、CI、Dockerfile/compose（未实测 build）。
- 领域模型 10 表；合成数据集：上海/合肥双工厂、EV-X1 三级 BOM
  （电池包→模组→电芯等）、电芯短缺、PO 延期、库存不平衡、替代料。
- 影响引擎：BOM 展开（含报废率、路径追溯）、环检测阻止计算、单位/
  断链校验、MRP 净需求、净缺口、可产数量二分、供应商延期对比、
  数据完整性检查。API 6 个端点。
- 实测演示：上海单计划 200 台可产 140 台；电芯延期 14 天可产 64 台。
- 测试 19 passed（引擎 13 + API 6）。修复内存 SQLite 多连接空库问题
  （StaticPool）。
- 未推 GitHub（等负责人确认）。
