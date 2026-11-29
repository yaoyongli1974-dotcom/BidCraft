# BidCraft v0.34.2 遗留风险

1. Docker 构建与非 root/health-check/compose 校验：本地环境无 Docker 守护进程，未执行；需在具备 Docker 的 CI Runner 上验证（非阻断核心资金安全）。
2. GitHub Actions 云端 9 作业全绿：本地无法触发云端运行；workflow 与生成器已本地校验，但云端结果为未验证。
3. 告警状态与对账退避为有界进程内状态：多 worker 部署下不共享，可能出现重复通知或重复扫描；若要跨进程一致需新增状态表与 Migration，本轮按最小改动原则未做。
4. pg_dump/psql 客户端由本地解包的 PostgreSQL 17.12 提供，与 CI 的 postgres:16-alpine 服务版本不同；语法兼容已验证，但 CI 版本组合未在本地复现。
5. 前端未修改；未执行本地 web 测试以外的新页面回归（本轮无 UI 变更需求）。
