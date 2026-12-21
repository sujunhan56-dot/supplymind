# 任务看板

状态：待办 / 进行中 / 待验收 / 已完成 / 阻塞。每项含验收标准与依赖。

## 已完成
- [x] SM-001 P0 项目初始化：目录、依赖、CI、Dockerfile、git 仓库。
  验收：pytest 可跑、CI 配置存在。依赖：无。
- [x] SM-002 P0 领域模型与数据库设计（10 张表含审计日志）。
  验收：建表+种子数据可重复初始化。依赖：SM-001。
- [x] SM-003 P0 合成数据集：双工厂、三级 BOM、短缺/延期/不平衡/
  已验证与未验证替代料。验收：seed 幂等、数字可手算复核。依赖：SM-002。
- [x] SM-004 P0 BOM 展开+环检测+单位/断链校验。
  验收：手算用例通过、成环阻止计算。依赖：SM-003。
- [x] SM-005 P0 MRP 净需求与净缺口（安全库存/已分配/在途分桶）。
  验收：上海单电芯缺口手算一致。依赖：SM-004。
- [x] SM-006 P0 可产数量与供应商延期前后对比。
  验收：可产数紧致性测试（+1 必缺料）。依赖：SM-005。
- [x] SM-007 P1 API 层与完整性检查接口。验收：API 测试通过。依赖：SM-005。

- [x] SM-008 P0 Phase 4 方案引擎（Day 3）：替代料/跨厂调拨/采购加急/
  拆分交付/组合共 5 套候选，成本-交期-风险显式规则排序，MRP 模拟验证。
  验收：组合方案 140->200 台全覆盖，手算测试通过。依赖：SM-006。
- [x] SM-009 P0 Phase 5 审批执行（Day 4）：DRAFT->VALIDATED->
  PENDING_APPROVAL->APPROVED->EXECUTED->ROLLED_BACK，职责分离、幂等键、
  乐观锁版本、事务执行、回滚一致性检查、审计日志。依赖：SM-008。

- [x] SM-010 P1 测试扩到 100+：110 passed。补累计可行性、回滚快照基线、
  幂等重放状态、双会话版本冲突、异常数据与 API 校验。依赖：SM-009。

- [x] SM-011 P2 Phase 6 Agent 规则解析（无 Key）：app/agent.py，
  6 类意图（延期/缺口/方案/BOM/总览/完整性），数字全走 engine/plans，
  无法解析返回不支持+示例，批准/执行类请求拒绝。+33 测试。依赖：SM-008。
- [x] SM-012 P2 Phase 7 Dashboard：app/static/index.html（FastAPI 静态
  托管原生 HTML/JS，非 React，已诚实标注），总览/BOM 依赖/方案对比/
  审批管理/执行回滚记录，合成数据明示。+6 测试。依赖：SM-009。
- [x] SM-014 P2 前端产品化改造：ERP 风格左侧导航九模块（工作台/生产
  订单/物料管理/BOM 管理/采购管理/异常管理/处置方案/审批中心/系统
  审计），业务界面删除开发者说明与宣传文案；新增 /workbench
  /production-orders /materials /purchase-orders /exceptions
  /bom/{code}/tree 读模型接口，异常详情串联影响分析→方案→审批→
  执行→回滚→审计，BOM 树展开折叠。159 passed，覆盖率 94%。
  依赖：SM-012。未推 GitHub。

- [x] SM-016 P1 决策 Agent 阶段一：动态任务编排（Playbook+状态机按工具
  结果分支，五场景不同轨迹）、类型化工具注册表（权限/预算/去重）、
  探查结果经 ProbeContext 传生成器（不可用资源不生成、替代全覆盖
  跳过深探查）、AgentRun/ToolCall 真实轨迹落库、快照哈希与
  replay-check（只校验不重跑）、AgentRun 与异常生命周期状态隔离、
  异常详情决策分析面板。固定策略候选，无 LLM/OR-Tools/策略搜索。
  187 passed，覆盖率 93%。依赖：SM-015。未推 GitHub。
- [x] SM-015 P1 人工异常上报与生命周期：exception_cases/exception_events
  两表，来源区分系统自动检测/人工上报，五状态生命周期与历史审计，
  关闭权限与原因，重复提交幂等，人工异常关联订单进入影响/方案/审批/
  执行闭环，执行验证自动解决、回滚重开，系统异常重算解决/重开。
  173 passed，覆盖率 94%。依赖：SM-014。未推 GitHub。

## 待办（下一步一件）
- [ ] SM-013 P3 Docker 实测、截图、README 发布版。依赖：SM-012。
  已完成部分：scripts/demo.py 端到端演示+测试、Dockerfile 非 root/
  健康检查、.dockerignore、README/TEST_REPORT 更新至 331 测试、覆盖率 92%（pytest-cov）、
  compose/CI/README 口径静态守卫测试、
  docs/DEMO.md 演示路径与发布前待验证清单（Docker/CI 步骤）、
  界面真实截图 screenshots/ 四张（工作台/异常详情/BOM/处置方案，
  README 已引用，守卫测试防删除/断链；异常详情图为 SM-015 前版本，
  本环境无浏览器二进制，待有浏览器环境重截含上报表单/决策分析面板）。
  阻塞：本环境无 Docker（镜像未实测，不宣称一键启动已验证）；
  本地 331 推送等负责人验收后确认。

## 阻塞
- Docker 镜像未实测：云端无 Docker（见 BLOCKERS.md），不阻塞开发。
- GitHub：远程至 3C（8f8d9d2，CI #8 259 passed）；本地 3D-A 至审计表硬化 331（e60a8a2）未推，等负责人验收后确认推送。

- [x] SM-017 P1 阶段二多目标优化：2A 弧目录/共享池/整单加急/残余拆分，
  2B OR-Tools MILP Pareto+MRP 验证，2C 决策集成/回退/前端对比，
  2D 回退/权限/幂等/超时/无解测试。205 passed，覆盖率 93%。
- [x] SM-018 P1 阶段三 3A LLM 增强层：Provider/Mock/Null、结构化抽取、
  Pydantic 与实体校验、缺失识别、Prompt Injection 防护、工具建议改变
  探查路径且采纳/拒绝入轨迹、Pareto 结构化指标引用护栏。224 passed，
  覆盖率 92%。无 Key 回退；真实模型未实测。依赖：SM-017。已推 GitHub
  （远程 a7af38b，CI #6 224 passed/0 skipped，OR-Tools CI 实跑）。
- [x] SM-019 P1 阶段三 3B 多轮澄清：规则算槽位、LLM 组织提问、
  最多 2 轮、模板回退、注入防护、会话落库、建议轨迹。237 passed，
  覆盖率 93%。无 Key 可用；真实模型未实测。依赖：SM-018。已推 GitHub
  （远程 26e5000，CI #7 237 passed/0 skipped，OR-Tools CI 实跑）。
- [x] SM-020 P1 阶段三 3C Pareto 解释生成：结构化指标引用、服务端
  渲染数字、推荐/备选覆盖校验、一次修复重试、模板回退、注入防护、
  决策轨迹与只读解释接口。259 passed，覆盖率 92%。无 Key 模板回退；
  真实模型未实测。依赖：SM-019。已推 GitHub（远程 8f8d9d2，CI #8 259 passed/0 skipped）。

## 阶段三 3D backlog（3B 会话审查登记，暂不扩大本阶段范围）
- [x] SM-021 P1 阶段三 3D-A 会话安全已完成（SM-022，271 passed）：以下三项为 SM-019
  会话边界审查发现，已登记待 3D 处理，不阻塞 3C，本阶段不改业务代码。
  依赖：SM-019（3C 为 SM-020，3D 在其后实施）。
  - [x] 3D-1 重复提交幂等保护：现状无幂等键，同一回答重复提交
    （双击/重试）会各消耗一轮，可能把 2 轮用满转人工表单；不扩权，
    属可用性风险。修复方向：回答接口接受幂等键（会话内唯一），
    或以回答哈希在窗口内去重；重放返回首次结果且不消耗轮数。
    验收：同键重放不增加 answers_received、结果一致，有测试覆盖。
  - [x] 3D-2 并发回答乐观锁：现状 answer_clarification 为读状态→
    抽取→answers_received+=1→commit，无版本列/条件更新；两个并发
    请求可能都通过状态检查，后写覆盖先写（lost update），理论上
    可绕过轮数上限或丢失槽位合并。SQLite 写锁只串行化 commit，
    不防读-改-写竞态。修复方向：会话表加 version 列，条件更新
    （WHERE version=? 或 answers_received=? 原子递增），冲突返回
    409 或有限重试。验收：并发回答测试证明轮数不超限、槽位不丢失。
  - [x] 3D-3 会话 code 鉴权与限流：现状无鉴权/归属校验，会话
    code（CLR-+12 位 hex，48 bit）即 bearer 凭证，拿到 code 即可
    读/答，接口无限流，存在枚举猜测面；影响限于结构化槽位与
    历史哈希（澄清不创建异常/方案、不改库存）。修复方向：加长
    随机码（如 128 bit）、绑定用户/actor 归属校验、对 start/answer/
    get 接口限流，必要时加会话过期。验收：跨用户访问被拒绝、
    超限返回 429，有测试覆盖。

SM-022 3D-A 完成：幂等键绑定内容哈希（同键同内容重放不耗轮含终态、
异内容 409、与会话更新原子提交）；version 条件更新乐观锁（并发 409
不合并、写事务外等 LLM、文件型 SQLite 真并发测试）；secrets 128bit
code；actor 归属一致性（非身份认证）；24h 过期；单进程限流（非分布
式）；旧库迁移测试。271 passed，覆盖率 92%。SM-023 补充修订：
限流器过期 key 周期清扫防内存无限增长；同键同内容/同键异内容
双线程真并发正式测试。274 passed，覆盖率 92%。SM-024 3D-B-A 预算框架完成：
RuntimeBudget/BudgetPolicy/BudgetedProvider，逻辑 4/尝试 12/
修复 1/Token 60000/输出 1024/总时限 60s 默认可配置，调用前
原子预留、响应后结算、未知不记零、超时不释放，决策建议与
解释共享预算、澄清按操作隔离，max_tokens 实际下发。291
passed，覆盖率 92%。SM-025 3D-B-B Token 与成本核算完成：
usage 规范化（provider_reported/estimated/unavailable、总量
不一致重算标记、失败不记零）、版本化价格配置与单价快照、
未知成本记 None 不记零、单次/每日成本预算调用前预留结算、
成本上限开启但价格未知对真实 Provider fail-closed、Mock 仅
豁免真实成本限制。预算并发保证仅单进程内共享 RuntimeBudget
实例（日账本同为单进程），非跨进程/分布式控制。309 passed，
覆盖率 92%。3D-B-C 必须解决遗留项：原始 Provider 内部重试
尚未上移治理层、传输尝试预算不能完整统计内部重试、60s
总时限未覆盖内部全部重试与等待，统一治理后须重新验证实际
传输次数、总时限与预算结算。SM-026 3D-B 审计表完成：llm_call_records 逐传输尝试持久化
（runtime_run_id/logical_call_id/attempt_no/operation 关联，
reserved 行调用前提交、审计写失败 fail-closed 不发模型调用、
结算失败显式报错且行保持 reserved、预算拒绝 attempt_no=0
落库）；每日成本上限改由审计表持久化统计（同事务检查+预留，
跨重启/同库多进程共享，非分布式共识）；四条真实路径经
provider_from_env(session_factory) 接线，审计用独立 session
不污染业务事务；不存 Key/Prompt/原文/响应，未知成本 NULL。
319 passed，覆盖率 92%。2026-12-21 审计表三缺陷修复
（2390092）：逐尝试独立结算、reserved TTL 恢复（mark_sent 区分
未发出 released/已发出 unknown）、reserve_attempt 每尝试日上限
等原子预检，新增 9 项硬化测试，328 passed、覆盖率 92%，未推，
未进重试治理。启动恢复扫描接线（e60a8a2，startup_audit_recovery
幂等扫描、失败非致命保守占用），331 passed、覆盖率 92%，未推，
待负责人验收。
3D-B 后续子阶段（重试治理）、
3D-C/D 未实施，
OR-Tools 生产依赖决策（方案甲）留 3D-D 落地。真实模型未调用。
