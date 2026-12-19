# v0.35.0 RC1 最终验收报告（2026-12-17）

## 结论

**CONDITIONAL PASS（条件通过）** — 代码修复、SQLite/PG 测试、迁移、真实文件压测与前端验证完成；因**真实客户样本、真实 OCR 执行**缺口，不宣称生产级 PASS。

## 任务书 P0 验收

| 项 | 结果 | 证据 |
| --- | --- | --- |
| 图片身份信息未处理不能显示通过 | 通过 | `requires_image_replacement` + `image_pending` 阻断；`test_anonymize_images` 8 passed |
| OCR 未检查不误判通过 | 通过 | `unchecked/failed` 计数进入 passed 判定与报告；`test_anonymize_images` |
| 原文件 SHA256 不变 | 通过 | 单测 + 压测全部样本 `source_sha_unchanged=true` |
| 脱敏副本真实生成 | 通过 | 副本 SHA256/内容校验、关系文件校验；50MB 真实副本生成 |
| 最终交付 SHA256 == sanitized_sha256 | 通过 | `match_anonymization_job` 精确匹配；source 匹配被拒；跨项目/取消/未完成不匹配 |
| 质检报告绑定当前 artifact | 通过 | report.artifact_id/sha256 + check 绑定；`_condition_blind_check` 校验 |
| 文件变化后质检立即失效 | 通过 | `check_is_stale`；单字节变更用例 + final 409 |
| 旧暗标任务不能替代当前文件 | 通过 | 无兜底匹配；旧/取消/跨项目用例 |
| 最终交付里程碑不能绕过门禁 | 通过 | delivery 条件、final 门禁与审计 |

## 任务书 P1 验收

| 项 | 结果 | 证据 |
| --- | --- | --- |
| 大文件暗标任务真实异步 | 通过 | 202 + Job 队列 + worker；`test_anonymization_async` 6 passed |
| Worker 崩溃/取消/重试幂等 | 通过 | Job failed/cancelled 状态、重跑幂等用例 |
| 平台未发布模板不可公开读取 | 通过 | 状态矩阵 6 状态 + 管理员；23 passed |
| ORM 与迁移外键一致 | 通过 | 0031 + create_all 对照；SQLite 17 passed / PG 3 passed |
| SQLite/PostgreSQL 迁移通过 | 通过 | test_alembic + tests/postgres 1052 passed |
| PDF 无文本层不虚假通过 | 通过 | `DQ-PDF-NO-TEXT` blocking + measured=False；用例 |
| 企业统计数据真实且隔离 | 保持 | 既有 metrics 逻辑 + 指标测试全部通过 |
| 原有功能无回归 | 通过 | 后端全量、前端 524、导出/商业/MCP 套件通过 |

## 最终输出

1. 基线 HEAD：`8edf4258045a6db1b26a9c339d5a1d21a4d633f2`
2. 最终 HEAD：见提交记录（本轮修复提交，不合并 main）
3. 提交：按专项拆分（见 git log）
4. 修改文件：见提交 diff 与 API_CHANGELOG
5. 数据库迁移：0031_anonymization_fk_integrity（单 head）
6. 外键约束：SQLite/PG 与 ORM 一致（CASCADE）
7. OCR 图片处理：图片记录/强制替换/复扫一致/未检查不通过
8. SHA256 证据链：sanitized 精确匹配、source 仅来源证明、无兜底
9. 异步 Worker：scan/apply phase、fencing、取消、幂等
10. 模板权限：状态矩阵通过
11. PostgreSQL：1052 passed
12. 性能：10/30/50MB 真实文件秒级；不含 OCR 执行
13. 全量测试：见 TEST_REPORT
14. P0/P1 剩余问题：0 已知代码缺陷；条件项见下
15. 结论：**CONDITIONAL PASS**

## 条件项（未关闭，不伪造通过）

1. 真实客户脱敏招标/投标样本未取得（仅仓库夹具 + 生成 DOCX）。
2. 本机无 tesseract：真实 OCR 图片识别与替换后 OCR 复核未执行（回调注入测试通过）。
3. CI 远端 GitHub Actions 本轮未触发（按纪律未创建新 Tag/Release；现有 v0.35.0 Tag/Release 指向修复前提交）。
4. 既有孤儿行数据库若存在，0031 会跳过约束并告警，需人工清理后补迁移。
