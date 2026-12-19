# 安全报告（v0.35.0）

## 权限与隔离

- 所有项目级新接口统一走 `_project(db, ref)` 授权：非成员与不存在项目返回 404（不泄露存在性），viewer 写操作 403，豁免/强制导出为 owner/admin。
- 跨项目 IDOR 防护：finding/report/check/milestone/task/template 均按项目或企业归属二次校验；差分接口拒绝跨项目报告。
- 企业资产推荐与生命周期接口基于企业成员关系与 `accessible_enterprise_ids`，测试覆盖跨企业不可见。
- 模板中心：个人/企业/平台作用域分离；企业模板只能经企业接口写入，非 owner 不可管理；不可见模板返回 404。

## 文件安全

- 上传大小与类型校验：暗标 DOCX ≤50MB 仅 .docx；交付质检 DOCX/PDF ≤50MB（魔数 + 扩展名双校验）；整改证据 ≤20MB 白名单扩展名；模板文件大小受限并服务端重新校验；任务附件限制大小并净化文件名。
- 路径安全：整改证据按 finding 登记列表查找存储名，拒绝路径穿越（`../` 探测不返回文件）；导出/脱敏副本写入项目专属目录；审计只记录文件名/哈希，不记录服务器绝对路径。
- 原文件保护：暗标脱敏只读原文件并记录源 SHA256；交付质检前重算 SHA256 防止“检后换文件”；脱敏副本原子落盘，失败清理。

## 数据一致性与审计

- 重要写操作均写 `AuditLog`：暗标 scan/confirm/apply/cancel，交付质检 create/waive/force，质量整改 assign/evidence/status/reopen，模板 create/update/version/instantiate/delete，里程碑与任务变更，投标结果登记/删除，经营指标推荐。
- 强制豁免/强制导出审计包含文件指纹、原因、被越过 finding 的证据/页码/位置，满足追溯要求。
- 历史质量报告不可变；无删除报告/finding 的写接口。

## 本轮发现并修复的问题

1. `delivery_quality` 报告视图接口参数 `type` 遮蔽内建函数导致 500（改为显式 `Project` 类型查询）。
2. 交付质检详情中文件已变更时仍显示 `waived`（豁免优先于 stale），已修正为 stale 优先判 `blocked`，与门禁一致。
3. 迁移 0030 在 SQLite 下添加/删除带外键列失败，已调整列定义与 downgrade 策略。
4. 暗标任务时间戳直接 `isoformat()` 未带时区（违反 naive timestamp 序列化约束），已统一使用 `clock.iso_beijing`。
5. 测试硬编码路由数/迁移 head/报告键集合随新增功能失效，已改为动态/下界断言。

## 残余风险与缺口

- 本地无 PostgreSQL 服务，PG 专项安全/并发用例未在本机执行（CI PostgreSQL job 覆盖）。
- 图片 OCR 未内置，图片内敏感文字依赖人工确认（未检查项明确标注，不计为通过）。
- 模板/证据上传的恶意文件处理以类型/大小/路径校验为主，未引入杀毒引擎。
