# SupplyMind 演示与发布清单（SM-013）

全部数字来自合成数据集（`app/seed.py`），不代表真实企业。数量由确定性
Python 引擎计算，规则 Agent 只做意图解析、不算库存/缺口；无 LLM API Key
即可完整演示。

## 5 分钟演示路径

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q          # 期望：331 passed（本地；远程 CI #8 为 259）
.venv/bin/python scripts/demo.py       # 期望输出见下
.venv/bin/uvicorn app.main:app         # Dashboard http://127.0.0.1:8000/
```

`scripts/demo.py` 期望输出（内存库，不改演示库）：

1. 上海订单 WO-2027-001 计划 200 台，按交期可产 140 台，
   叶子缺口 M001（三元锂电芯）+ M400（域控制器）。
2. 电芯供应商再延期 14 天：可产降至 64 台。
3. 规则 Agent 回答同一延期问题，数字与引擎直算一致。
4. 5 套候选方案（combined/transfer/expedite/substitute/split），
   推荐 combined，模拟可产 200 台全覆盖，成本 13352 元。
5. 校验→提交→审批（审批人与创建人不同，职责分离）→执行 EXECUTED；
   同幂等键重放不重复应用。
6. 回滚 ROLLED_BACK，库存与执行前快照精确一致，审计日志 5 条。

人工异常演示：异常管理 → 上报异常（类型/物料/工厂/风险/预计影响
日期/关联订单/情况说明）→ 提交后进入详情 → 开始分析看影响分析 →
生成处置方案（异常转处置中）→ 校验/提交审批 → 切换供应链经理批准 →
执行后异常自动已解决 → 回滚后自动重开为处置中 → 处理历史看全程记录。
关闭演示：详情页填关闭原因后关闭（计划员关闭会被拒绝，须供应链经理）；
系统自动检测异常不能直接关闭，处置验证后才可归档。

界面点击路径：工作台待处理异常 → 处理 → 异常详情影响分析 → 生成处置
方案 → 处置方案页校验并提交审批 → 顶栏切换当前用户为供应链经理 →
批准 → 执行 → 回滚 → 系统审计查看执行记录与审计日志。BOM 管理页可改
生产数量与工厂展开多级需求。页面为 FastAPI 静态托管的原生 HTML/JS，
非 React（README 明示，业务界面不放技术说明）。

## 发布前待验证（当前环境阻塞，不宣称已验证）

- [ ] Docker 实测（云端无 Docker）：在有 Docker 的环境跑
      `docker compose up --build`，验证镜像构建、非 root 用户、
      `/health` 健康检查、Dashboard 可访问后，再把 README 的
      「镜像未实测」改为已验证并记录日期/版本。
- [x] 界面截图（2026-12-19 产品化改造后重截）：工作台、异常详情、
      BOM 物料需求、处置方案四张，README 已引用，守卫测试防删除/断链。
- [ ] GitHub 推送本地 331：远程已至 3C（8f8d9d2，CI #8 259 passed）；
      本地 3D-A 至审计表硬化 331 未推，等负责人验收后确认推送，推送后
      核对 GitHub Actions CI 与本地数字一致。
