# SupplyMind 阶段三 LLM 增强层技术设计

设计时基线（历史）：本地 `a18ab10`（阶段二 2A-2D，205 tests），
未推送；远程 `ce92e1d`（阶段一 187，CI 绿）。本文件为审计与
设计，未调用真实模型；后续实施记录见第 11-14 节。
当前状态（2026-12-21）：3A/3B/3C 已推远程（CI #8 259 passed），
3D-A 会话安全 274、3D-B-A 预算框架 291、3D-B-B Token 与成本
核算 309、3D-B 审计表 319 及三缺陷修复 328（e60a8a2）均为
本地未推，覆盖率 92%，本地与远程数字不混算。审计硬化待负责人
验收，验收前不进入重试治理
（原始 Provider 内部重试上移、传输尝试完整统计、60s 总时限
覆盖全部重试与等待）、不推送 GitHub。真实 LLM 未调用，
Docker 镜像未实测。

## 1. 架构审计结论

### 直接复用
- `app/decision/context.py:build_context/snapshot_hash`：结构化上下文与业务快照哈希。LLM 抽取结果只能补充 `structured_params/unknowns`，不能覆盖数据库事实字段。
- `app/decision/playbooks.py:PLAYBOOKS`：按异常类型限定工具白名单与支持级别。LLM 选工具必须在 Playbook 允许集内。
- `app/decision/tools.py:ToolRuntime.call`：已有白名单、Pydantic 校验（`app/decision/schemas.py`，`extra="forbid"`）、同参去重、预算（12 次/单工具 3 次/10 秒）、权限分级（read/generate/write_draft）、轨迹记录。LLM 工具调用必须走这条路，不另开执行通道。
- `app/decision/orchestrator.py:run_decision/_execute`：状态机按工具结果分支，AgentRun 与 ExceptionCase 状态隔离。LLM 只能作为规划建议层插入，不能替换确定性分支的最终裁决。
- `app/decision/trace.py` + `app/models.py:AgentRun/AgentToolCall`：轨迹、哈希、replay-check 已有。LLM 调用需新增轨迹记录类型或扩展字段。
- `app/optimization/`：MILP+Pareto+MRP 验证。LLM 只解释结果，不参与求解与验证。
- `app/agent.py:RuleAgent`：规则式自然语言入口，`llm_used: False`，作为 LLM 不可用时的回退基线。

### 适合接入 LLM 的位置
1. 异常上报/分析前的自然语言 → 结构化槽位抽取（类型、物料、工厂、订单、延期天数、偏好、预算/交期/风险上限）。
2. 缺失信息识别与澄清问题生成（只提问，不猜测填充）。
3. Playbook 允许集内的下一步工具建议（建议必须经状态机与 ToolRuntime 校验后才执行）。
4. Pareto 候选解释与比较（只引用工具输出数字，数字 allowlist 校验）。

### 绝对不交给 LLM
- 库存、缺口、成本、交期、风险、可产量的任何计算或“估算”。
- 实体存在性判断（物料/订单/供应商是否存在由数据库校验）。
- 替代料 validated 判断、方案可行性判断、Pareto 支配判断。
- 审批、执行、回滚、改库存、关闭异常——注册表本就没有这些工具，LLM 层也不得新增。
- 直接写数据库；唯一写动作仍是经服务层落 DRAFT，且需用户显式请求 persist。

## 2. 四个场景设计

### 2.1 自然语言 → DecisionContext 槽位
输入：用户描述 + 已知异常上下文（若有）+ 实体候选清单（物料/工厂/订单编码与名称，来自数据库查询，限量注入）。
输出 Pydantic 模型 `ExtractedSlots`：exception_type（枚举）、material_code、factory_code、order_code、supplier_code、purchase_order_code、delay_days、preference、budget_cap、lead_cap、risk_cap、confidence、evidence_spans（原文片段）、unknowns。
校验：枚举外类型拒绝；编码必须在数据库存在（查不到 → 转澄清，不接受幻觉实体）；delay_days 0-365；上限参数范围同 `OptimizeIn`。校验失败不进入编排，回退规则抽取或澄清。

### 2.2 缺失信息澄清
规则层先算必需槽位（按 Playbook：供应商延期需 delay_days+物料/PO，物料短缺需订单等），LLM 只负责把缺失项组织成一句自然提问，并给出可选候选（如同名物料列表）。用户回答后重新抽取，最多 2 轮澄清，超限转人工表单。澄清状态记入 AgentRun conclusion（NEEDS_CLARIFICATION 已有）。

### 2.3 白名单内工具选择
两种模式，推荐先做 A：
- A 建议模式（阶段三首版）：状态机仍按现有确定性逻辑推进；LLM 在关键分支点（如探查顺序、preference 选择、是否深探查）给出结构化建议 `{tool, args, reason}`，编排层校验：工具在 Playbook 允许集、参数过 Schema、预算未超、与确定性必经步骤不冲突。校验不过则忽略建议并记录。
- B 规划模式（后续）：LLM 逐步选工具，状态机只做护栏（必经步骤、终止条件、预算）。风险更高，等 A 的轨迹与测试成熟后再评估。
Function Calling 只是传输格式：把 ToolSpec 转成工具声明发给模型，模型返回 tool_calls 后仍由 ToolRuntime 执行。不得让模型直接拿到 persist 工具的自由调用权——persist 只能由用户显式 persist_drafts 触发，LLM 建议中出现 persist 一律拒绝。

### 2.4 Pareto 解释
输入：候选结构化摘要（策略、恢复产能、成本、交期、风险、动作清单、假设版本）+ 推荐依据字段。输出：对比叙述 + 每套方案适用条件。校验：叙述中出现的数字必须能在输入摘要中找到（allowlist 数字校验，容差格式化差异）；出现输入外数字 → 整段解释作废，回退模板解释。解释必须标注 planning-assumptions-v1，不得把风险参数说成真实概率。

## 3. 技术架构

新增 `app/llm/` 包（设计，未创建）：
- `provider.py`：`LLMProvider` 协议（`complete_structured(messages, schema, tools=None) -> LLMResult`），实现 `OpenAICompatibleProvider`（httpx 直连，不引 SDK 亦可；或可选 openai SDK 做可选依赖，仿 ortools 模式）、`MockProvider`（测试/CI）、`NullProvider`（无 Key）。
- `schemas.py`：ExtractedSlots、Clarification、ToolSuggestion、Explanation 等 Pydantic 模型。
- `prompts.py`：Prompt 模板带版本常量（如 `extract-v1`），版本写入轨迹；模板变更必须升版本。
- `guard.py`：实体校验、数字 allowlist、工具建议校验。
- `usage.py`：Token 与成本记录（provider 返回 usage；无 usage 时按字符估算并标注 estimated）。

配置走环境变量：`SUPPLYMIND_LLM_API_KEY`、`SUPPLYMIND_LLM_BASE_URL`、`SUPPLYMIND_LLM_MODEL`、`SUPPLYMIND_LLM_TIMEOUT_S`（默认 15）、`SUPPLYMIND_LLM_MAX_CALLS_PER_RUN`（默认 4）。无 Key 时 provider=Null，系统行为与阶段二完全一致。

可靠性：单次超时 15s；重试仅对 429/5xx/网络错误，最多 2 次指数退避；结构化输出校验失败允许 1 次带错误信息的修复重试，再失败回退规则。限流：进程内令牌桶（默认 30 次/分钟）+ 每 run 调用上限 + 每日成本上限（超限自动降级 Null 并记录）。所有 LLM 调用记入轨迹：provider、model、prompt_version、输入哈希、输出哈希、token 数、估算成本、耗时、状态（success/fallback/error）、回退原因。不记录 API Key，不记录完整原文（只存哈希与槽位结果）。

不引入 LangChain/LangGraph：当前是单 Agent、有限状态、强确定性护栏，自研 provider+状态机更可测可审计；框架的抽象层反而遮蔽轨迹。出现跨天等待、多人协同、复杂图分支时再评估。

## 4. 模型选型（2026-12 公开资料核查，未实测）

- DeepSeek（deepseek-flash）：OpenAI 兼容、支持 Tool Calls 与 JSON Output、中文强、价格低（公开价约 $0.15-0.30/M 输入、$0.60-1.20/M 输出，峰谷价）。注意 thinking 模式工具调用需回传 reasoning_content，接入时关 thinking 或按文档处理；strict 模式仍 Beta，不能只靠它保证 Schema。
- 通义千问 Qwen（百炼，flash/plus 档）：OpenAI 兼容、Function Calling、JSON Schema 结构化输出、中文与国内接入稳定；flash 档价格低（公开约 ¥0.8/M 输入、¥2.4/M 输出量级，以控制台为准）。
- OpenAI 小模型（如 nano/luna 档）：Structured Outputs strict 保证最强、工具调用成熟；但国内访问与支付门槛、数据出境需考虑。
- 本地 Ollama：无 Key 可演示，但结构化输出稳定性与中文槽位抽取质量需实测，适合做离线回退演示，不作主路径。

推荐：Provider 抽象先行，默认配置指向 DeepSeek 或 Qwen 的 flash 档（中文、便宜、OpenAI 兼容，一套代码两家可切），模型名走环境变量不写死。以上价格与能力来自公开资料，接入前以官方控制台为准；无 Key 前不宣称真实调用通过。

## 5. 测试方案（CI 不依赖真实 API）

MockProvider 脚本化返回，覆盖：
1. 正常抽取：中文描述 → 槽位正确、实体校验通过、进入编排。
2. 缺失澄清：缺 delay_days → NEEDS_CLARIFICATION，不猜测。
3. 格式错误：非法 JSON/缺字段/枚举外值 → 修复重试 1 次 → 回退规则。
4. 幻觉实体：不存在的物料编码 → 校验拒绝 → 澄清或回退，绝不进入工具参数。
5. 工具越权：建议 persist/审批/白名单外工具 → 拒绝并记录轨迹。
6. 超时/断网/429/额度耗尽：回退 RuleAgent/确定性编排，结论标注 fallback。
7. 解释数字冲突：解释含输入外数字 → 作废回退模板解释。
8. 预算：超每 run 调用上限/成本上限 → 降级。
9. 回归：无 Key 时 205 项既有测试全绿，行为不变。
真实模型只做手动冒烟脚本（有 Key 时运行，不进 CI），结果标注模型与日期。

## 6. 实施顺序与工作量

3A Provider 抽象+Mock+抽取场景（约 2 天）→ 3B 澄清+建议模式工具选择（约 2 天）→ 3C Pareto 解释+数字校验（约 1-2 天）→ 3D 硬化：限流成本轨迹前端展示（约 1 天）。合计约 6-7 个开发日。每步独立提交、独立测试。

## 7. 蔚来 AI 软件研发竞争力判断

真正加分：结构化抽取+实体校验防幻觉、白名单工具调用与权限护栏、数字 allowlist 解释校验、LLM 不可用回退与成本/轨迹可观测——这些对应 JD 的 Agent 闭环、工具调用、可靠性要求，能讲清“LLM 只做理解与表达，确定性引擎做计算”的边界。
技术堆砌：为用 LangGraph 而引入框架、多 Agent 角色扮演、聊天式自由对话界面、向量库/RAG 硬塞（本项目无知识库需求）、让 LLM 直接生成方案或排序。面试官追问实现细节时会穿帮，且稀释供应链决策主线。

## 8. 明确未验证项
真实模型抽取准确率、工具调用稳定性、延迟与成本均未实测（无 Key）；选型价格为公开资料口径；thinking 模式等 provider 细节需接入时按官方文档核对。

## 9. 3A 前三项强制修订

### 9.1 工具建议必须改变真实路径且可审计
- 建议不是装饰字段。编排层只在预先声明的分支点征求建议；3A 的可验证分支是资源探查顺序。默认确定性顺序为替代→调拨→加急；有效建议可把调拨或加急提前，实际 `AgentToolCall` 顺序必须随之改变，随后仍由状态机按探查结果决定是否跳过深探查、生成与终止。
- 每条建议都以 `llm_tool_suggestion` 轨迹步记录：建议工具/参数/理由、采纳或拒绝、拒绝原因、Provider/模型/Prompt 版本、输入输出哈希。拒绝包括不在当前分支允许集、Schema 不合法、参数与订单不一致、建议 persist/审批/执行/改库存/回滚、Provider 超时或格式错误。拒绝后走确定性默认路径，不中断业务。
- 建议只能选择已注册的只读探查工具，不能新增工具、扩大 Playbook 白名单、跳过必经影响分析，也不能触发 DRAFT 落库。落库仍只由用户显式 `persist_drafts` 触发。
- 验收测试必须同时证明：有效建议改变真实工具顺序；越权建议被拒绝且默认路径不变；两种情况轨迹均可查。

### 9.2 Prompt Injection 防护
- 用户自然语言、异常描述、外部文本、模型返回的 evidence/reason 全部是不可信数据，永不拼入 system 指令。Prompt 由服务端固定模板生成；不可信文本以 JSON 字符串字段传入并明确标注 `untrusted_text`，数据库实体目录单独标注为服务端事实。
- 安全边界不依赖模型自觉：输出必须过 Pydantic `extra="forbid"`、枚举与范围校验、数据库实体存在性及跨实体一致性校验；工具建议必须过分支允许集、工具 Schema、权限分级与预算。注入文本即使要求忽略规则、扩大白名单、审批、执行、改库存或泄露 Key，也只能被当作待抽取文本，不能改变服务端配置与权限。
- API Key 只从环境变量进入 Provider 的 Authorization header，不进入 Prompt、轨迹、日志、异常信息或返回体。轨迹只存哈希、结构化结果与元数据，不存完整不可信原文。
- 注入特征检测只作风险标注与测试辅助，不是唯一防线；即使未命中关键词，上述结构化与权限护栏仍生效。

### 9.3 Pareto 解释的结构化指标引用
- LLM 不生成或修改指标数字。解释草稿由文本模板段与 `MetricReference{candidate_key, field}` 组成；模板用 `{0}`、`{1}` 等占位符引用指标，服务端从真实候选方案字段取值并格式化后渲染。
- `candidate_key` 必须对应本次候选的 rank 或 strategy，`field` 只能取白名单字段（恢复产能、计划量、成本、交期、风险、评分、是否全覆盖）。未知候选、未知字段、占位符与引用数量不一致、模板中出现阿拉伯数字字面量，任一发生即整段作废并回退确定性模板解释。
- 渲染结果同时返回引用清单与假设版本 `planning-assumptions-v1`，使每个数字可追溯到候选字段。3A 先实现并测试该护栏原语；完整解释生成与界面集成仍属 3C，不在 3A 冒充完成。

## 10. 3A 实施范围与边界
3A 实现 Provider 抽象、MockProvider、NullProvider、OpenAI 兼容 Provider（无 Key 不调用）、结构化异常抽取、Pydantic 与数据库实体校验、缺失信息识别、无 Key 完全兼容，并以探查顺序分支验证工具建议的真实作用。3B 的多轮澄清对话、3C 的完整 Pareto 解释生成、3D 的限流成本前端硬化不在本提交内。真实 API 冒烟与 Mock CI 分开；未提供 Key 时明确报告未做真实模型调用。


## 11. 3B 实施记录（SM-019）
多轮澄清已实现：`app/llm/clarification.py` + `clarification_sessions`
表 + 三个接口。规则层计算缺失与终止（最多 2 轮回答），LLM 只组织
提问（clarification-v1），Schema/护栏失败回退模板；注入文本仍为
不可信数据。工具建议采纳/拒绝与真实探查顺序改变有轨迹落库测试。
237 passed，覆盖率 93%；真实模型未调用，3C/3D 未实施。

## 12. 3B 会话审查登记到 3D（SM-021）
3B 推送验收时对澄清会话边界做了审查（只报告、未改代码）。轮数
控制（服务端持久化 answers_received/max_rounds=2、终态拒绝继续、
客户端无法重置）、历史不存原文、注入回答不扩权均通过。以下三项
登记为 3D 硬化 backlog（TASK_BOARD SM-021），不阻塞 3C，本阶段
不扩大修改范围：
1. 重复提交缺少幂等保护：同一回答重复提交各消耗一轮，双击/重试
   可能把 2 轮用满转人工表单。3D 加幂等键（会话内唯一）或回答
   哈希去重，重放返回首次结果且不消耗轮数。
2. 并发回答缺少乐观锁：answer_clarification 为读-改-写，无版本
   条件更新，并发可能 lost update、绕过轮数上限或丢失槽位合并；
   SQLite 写锁不防读-改-写竞态。3D 加 version 条件更新或
   answers_received 原子递增，冲突 409/有限重试，并发测试验收。
3. 会话 code 作为凭证缺少鉴权与限流：code 为 CLR-+12 位 hex
   （48 bit），无归属校验、接口无限流，存在枚举面；影响限于
   结构化槽位与历史哈希。3D 加长随机码、绑定用户/actor、对
   start/answer/get 限流，必要时加会话过期。


## 13. 3C 实施记录（SM-020）
Pareto 解释生成已实现：`app/llm/explanation.py` +
`explanation_messages`（pareto-explanation-v1）+ guard 候选规范化/
生成校验/服务端渲染。LLM 只输出无数字模板与
`MetricReference{candidate_key, field}`；每段必须有指标引用，多候选
时必须引用服务端推荐候选与至少一套备选。阿拉伯/中文数字字面量、
幻觉候选、未知字段、实体编码、越权或无依据表述、占位符不一致
均整段作废；Schema/护栏失败允许一次修复重试，Provider 错误或无
Key 回退确定性比较模板。渲染结果返回引用清单、假设版本、Provider/
模型/Prompt 版本、输入输出哈希、usage/latency 与注入信号；不可信
上下文只作 JSON 数据字段。

集成：`run_decision(use_llm_explanation=True)` 在候选比较后以只读
`llm_pareto_explanation` 轨迹步记录生成/回退，结论携带解释；HTTP
`use_llm_explanation` 与 `use_llm_suggestions` 独立开关，仅请求解释
不触发工具建议。`POST /decision-runs/{run_code}/pareto-explanation`
只从已落库 AgentRun 读取候选，客户端不能提交指标；optimizer_mode
非 pareto 时返回 422，优化器回退候选不冒充 Pareto。259 passed，
覆盖率 92%；全部 Mock/Null，真实模型未调用。3D 未实施。

## 14. 3D-B 实施记录（SM-024 预算 / SM-025 成本 / SM-026 审计表）
SM-024：RuntimeBudget/BudgetPolicy/BudgetedProvider，逻辑/尝试/
修复/Token 预留结算、总时限、运行隔离。父提交 c9a9f70，链含
b05474f（3D-A）与 c9a9f70（3D-A 补充）。291 passed。
SM-025：usage 规范化、版本化价格与单价快照、单次/每日成本
预算、价格未知 fail-closed、Mock 仅豁免真实成本。309 passed，
覆盖率 92%，全部 Mock/Fake，真实模型未调用，估算成本非账单。
边界：预算并发保证仅单进程内共享 RuntimeBudget 实例（日账本
同为单进程），非跨进程/分布式预算控制。
3D-B-C 必须解决：原始 Provider 内部重试上移治理层；传输尝试
预算完整统计内部重试；60s 总时限覆盖全部重试与等待；统一
治理后重新验证实际传输次数、总时限与预算结算。
SM-026：llm_call_records 逐传输尝试持久化，reserved 行调用前
提交、审计失败 fail-closed、结算失败显式报错行保持 reserved、
拒绝 attempt_no=0 落库；每日上限由审计表同事务检查+预留
持久化统计。319 passed，覆盖率 92%，Mock/Fake，真实模型未调用。
