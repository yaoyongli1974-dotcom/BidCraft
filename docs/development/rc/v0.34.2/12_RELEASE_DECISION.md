# BidCraft v0.34.2 RC 放行判定

- 判定：**PASS**（云端 10/10 jobs success 后由 CONDITIONAL PASS 升级）
- 依据：所有 P1/P2 项完成并有真实测试证据；云端 10/10 jobs success，CI_REPORT.md 最终 PASS；本地容器运行时不可用不作为未验证项，改由云端 docker job 覆盖。
- 云端完整验证已完成（run 46270463989 / 46270470617，10/10 success，CI_REPORT.md PASS）；本地 Docker 守护进程不可用已由云端 docker job 覆盖。
- 禁止：本轮未自动部署生产、未发布正式版本、未虚构任何测试成绩。
