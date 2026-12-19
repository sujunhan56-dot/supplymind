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
  健康检查、.dockerignore、README/TEST_REPORT 更新至 187 测试、覆盖率 93%（pytest-cov）、
  compose/CI/README 口径静态守卫测试、
  docs/DEMO.md 演示路径与发布前待验证清单（Docker/CI 步骤）、
  界面真实截图 screenshots/ 四张（工作台/异常详情/BOM/处置方案，
  README 已引用，守卫测试防删除/断链；异常详情图为 SM-015 前版本，
  本环境无浏览器二进制，待有浏览器环境重截含上报表单/决策分析面板）。
  阻塞：本环境无 Docker（镜像未实测，不宣称一键启动已验证）；
  GitHub 发布等负责人确认。

## 阻塞
- Docker 镜像未实测：云端无 Docker（见 BLOCKERS.md），不阻塞开发。
- GitHub 公开发布：等负责人确认，未推送。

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
  覆盖率 93%。无 Key 可用；真实模型未实测。依赖：SM-018。未推 GitHub。
