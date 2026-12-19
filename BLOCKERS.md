# 风险与阻塞

- Docker 镜像未实测：云端无 Docker，Dockerfile/compose 仅静态编写
  并有静态守卫测试（SM-013），须在有 Docker 环境实测 build/健康检查
  后才可改口径，不宣称一键启动已验证。
- Dashboard 截图未做：云端无无头浏览器（2026-12-19 试装 Playwright
  Chromium 下载失败），不以静态图冒充；步骤见 docs/DEMO.md。
- GitHub 未推送：公开发布需负责人确认；本地 git 仓库已建。
- 真实 LLM Key 未验证：核心业务不依赖 Key；Phase 6 先做规则解析，
  LLM 路径接入后需真实 Key 端到端验证才可宣称。
- 数据为合成数据：所有演示数字标注合成，不代表真实企业。
- 风险：Phase 5 并发与回滚一致性是 P0 难点，预留最多时间；
  前端（Phase 7）可降级为只读 Dashboard 保 P0/P1。
