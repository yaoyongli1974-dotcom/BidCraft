# 企业智能模板中心设计（P1-02）

## 范围与复用

- 复用既有 DOCX 模板解析/校验能力（`documents/template_parser.py`）、项目模板实例化（`duplicate_project`）与导出格式模板（`export/templates.py`）。
- 模板作用域：`personal` 个人模板、`enterprise` 企业共享模板、`platform` 平台公共模板（受控扩展能力，本轮不开放交易市场）。
- 既有 `Project.is_template` 项目模板能力保持不变，`/projects/templates` 与 `/projects/templates/{id}/instantiate` 兼容。

## 数据模型（迁移 `0027_template_center`）

- `bid_templates`：id、name、scope、enterprise_id（FK enterprises CASCADE）、owner_id（FK users）、industry、category、tender_type、region、scoring_method、source、version、created_by、review_status、applicable_scope、use_count、enabled、file_sha256、stored_path、filename、size、parent_id、meta JSON、timestamps；索引 owner/review_status/scope_owner/enterprise。
- `bid_template_versions`：id、template_id（FK bid_templates CASCADE）、version、file_path、file_sha256、filename、size、meta、created_by、created_at、note；唯一约束 `(template_id, version)`。
- 模板元数据至少支持：名称、行业类型、工程类别、招标类型、地区、适用评分方法、来源、版本、创建人、审核状态、适用范围、使用次数。

## 版本与状态

- 新版本上传追加 `bid_template_versions` 行，不覆盖旧版本；支持版本列表与 `compare?from=&to=` 版本比较。
- 支持启用/停用（`enabled`）与审核发布状态流转（submit/approve/publish/reject/archive/reopen），非法跃迁返回 400/409。
- 模板实例化在项目 `meta` 中记录模板来源与版本引用快照；模板后续更新**不会自动改变已有项目**。

## 智能匹配

- `GET /projects/{ref}/template-matches` 根据招标解析出的工程类型/包件、技术要求、评分标准、项目特征与模板元数据（行业、类别、招标类型、地区、评分方法、适用范围）打分排序。
- 匹配结果返回匹配依据（`reasons`/`basis`），不是仅按模板名称关键词推荐。
- 仅对调用者可见的已启用模板匹配（个人 + 参与企业 + 平台）。

## 文件安全

- 上传内容为 base64，服务端重新校验大小/扩展名并使用既有 DOCX 模板解析校验；解析失败拒绝入库；文件存放在项目/企业专属目录，不经响应暴露服务器绝对路径。
- 权限：个人模板仅本人可见/管理；企业模板仅企业成员可读、企业 owner 可写；不可见或不存在统一 404，可见无写权 403；所有写操作审计（`template.create / update / version_add / instantiate / delete`）。

## API（均在既有 `/projects`、`/enterprise` 命名空间）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST / GET | `/enterprise/{enterprise_id}/templates` | 企业模板上传/列表（owner/成员） |
| GET | `/projects/templates/personal` | 个人模板 |
| GET / POST | `/projects/templates/center` | 可见模板列表（scope/keyword/industry/category）/ 上传 |
| GET / PATCH / DELETE | `/projects/templates/center/{template_id}` | 详情 / 元数据与状态 / 删除 |
| POST / GET | `/projects/templates/center/{template_id}/versions` | 上传新版本 / 版本列表 |
| GET | `/projects/templates/center/{template_id}/compare?from=&to=` | 版本比较 |
| POST | `/projects/templates/center/{template_id}/instantiate` | 从模板创建项目（不影响既有项目） |
| GET | `/projects/{ref}/template-matches` | 按招标信息智能匹配模板与依据 |

## 前端

- `TemplateCenterPanel`（挂载于 `EnterpriseTab`）：列表、上传、发布/停用、从模板创建项目。
- 测试：`tests/test_enterprise_template_center.py`、`tests/test_template_matching.py`、`web/src/components/TemplateCenter.test.tsx`。

## 限制与风险

- 平台公共模板为受控能力（仅管理员/受控入口写入），未实现模板市场、付费下载与跨租户评分。
- 版本比较基于文件解析结果与元数据差异，不生成 Word 级修订视图。
