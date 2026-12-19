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

## 待办（下一步一件）
- [ ] SM-013 P3 Docker 实测、截图、README 发布版。依赖：SM-012。
  已完成部分：scripts/demo.py 端到端演示+测试、Dockerfile 非 root/
  健康检查、.dockerignore、README/TEST_REPORT 更新至 155 测试、覆盖率 95%（pytest-cov）、
  compose/CI/README 口径静态守卫测试、
  docs/DEMO.md 演示路径与发布前待验证清单（Docker/截图/CI 步骤）。
  阻塞：本环境无 Docker（镜像未实测，不宣称一键启动已验证）、
  无无头浏览器（2026-12-19 试装 Playwright Chromium 下载失败，
  截图未做）；GitHub 发布等负责人确认。

## 阻塞
- Docker 镜像未实测：云端无 Docker（见 BLOCKERS.md），不阻塞开发。
- GitHub 公开发布：等负责人确认，未推送。
