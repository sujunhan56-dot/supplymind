# SupplyMind 演示与发布清单（SM-013）

全部数字来自合成数据集（`app/seed.py`），不代表真实企业。数量由确定性
Python 引擎计算，规则 Agent 只做意图解析、不算库存/缺口；无 LLM API Key
即可完整演示。

## 5 分钟演示路径

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q          # 期望：155 passed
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

Dashboard 点击路径：异常总览 KPI/订单表 → BOM 多级依赖 → 生成方案对比
→ 审批（换 actor 批准）→ 执行 → 执行/回滚记录与审计日志 → Agent 提问框
试「电芯供应商延期14天」「上海订单缺多少料」「生成处置方案」。
页面为 FastAPI 静态托管的原生 HTML/JS，非 React（已在页眉与 README 明示）。

## 发布前待验证（当前环境阻塞，不宣称已验证）

- [ ] Docker 实测（云端无 Docker）：在有 Docker 的环境跑
      `docker compose up --build`，验证镜像构建、非 root 用户、
      `/health` 健康检查、Dashboard 可访问后，再把 README 的
      「镜像未实测」改为已验证并记录日期/版本。
- [ ] Dashboard 截图（云端无无头浏览器；2026-12-19 尝试
      `playwright install chromium` 下载失败）：在有浏览器的环境按上面
      点击路径截总览/方案对比/审批三张图，存 `docs/screenshots/`，
      并在 README 引用；截图须保留页眉「合成数据」标注。
- [ ] GitHub 公开发布：等项目负责人确认后再推送；推送后确认
      GitHub Actions CI 绿（当前 CI 配置已建、未实测）。
