# 开发日志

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
