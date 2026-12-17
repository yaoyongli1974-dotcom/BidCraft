# 安全复审报告（v0.35.0 RC1）

## 权限矩阵复核

| 资源/动作 | 结果 |
| --- | --- |
| 暗标扫描/确认/apply/替换图片/取消 | 项目成员 + 写权限；非成员 404；viewer 403（中间件或写校验） |
| 图片替换文件类型 | 扩展名白名单 + PIL 解码 + 拒绝 MZ/ELF/#! 与 <script；≤5MB |
| 交付质检上传/waive | 上传写权限；waive 仅 owner/admin（403），原因 ≥4 字 |
| 导出 final 强制 | owner/admin；原因 ≥4 字；`delivery.final_force` 完整审计 |
| 平台模板读取 | 普通用户仅 `enabled+published`；管理员全量；未发布 404 |
| 企业模板 | 成员只读、owner 管理；外部 404 |
| 模板版本/比较/实例化 | 统一 can_read/can_write；实例化额外要求已发布 |
| 跨项目 IDOR | finding/report/check/template/里程碑均按项目或企业归属校验，跨项目 404 |
| 跨企业隔离 | 推荐/生命周期/材料包只使用 accessible_enterprise_ids；指标 SQL 层过滤 |

## 文件与数据安全

- 原文件只读：暗标扫描/脱敏前后 SHA256 校验；替换图片不覆盖原 DOCX。
- 原子写入：脱敏副本、替换图片、证据文件均临时文件 + `os.replace`；失败清理；替换后校验 ZIP 内媒体部件与关系文件。
- 交付质检：每次重算 SHA256，文件不一致 409；旧报告/旧豁免自动失效。
- 路径穿越：finding 证据下载按登记 stored_name 查找并限制目录；暗标图片替换按 finding 图片 part 校验归属。
- 审计：新增 `anonymization.scan.async / confirm / apply.async / image_replace / cancel`、`delivery_qa.*`、`delivery.final_force`、`template.*`、`milestone/task.*` 等；审计不含服务器绝对路径。

## 本轮发现并修复

1. 图片 OCR finding 确认不等于脱敏（已强制图片替换 + 通过判定纳入图片状态）。
2. 交付文件按 source_sha256 误匹配（已改为 sanitized_sha256 精确匹配、取消兜底）。
3. 平台模板未发布公开可读（已收紧）。
4. `delivery_quality` 报告视图参数 `type` 遮蔽内建函数导致 500（已修复）。
5. 交付质检 stale 时仍显示 waived（已改为 stale 优先 blocked）。
6. 异步 `?async=true` 未生效（已支持并要求 `purpose` 语义分离）。
7. 0030 迁移 SQLite downgrade 失败（batch 重建修复）。
8. 0025 外键缺失（0031 补齐）。

## 残余风险

- OCR 未内置（本机无 tesseract）：图片文字默认 unchecked，需人工替换/复核；不会误判通过。
- 未做独立渗透测试与恶意 DOCX 模糊测试（现有 ZIP/XML 解析有异常处理但非 fuzz 级）。
- PostgreSQL 并发正确性依赖 advisory lock，CI 环境需复跑。
