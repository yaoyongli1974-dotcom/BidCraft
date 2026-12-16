# 企业投标知识资产复用（P1-03）

## 资产分类（`bidcraft/knowledge_assets.py`）

10 类：优秀技术方案、工程项目案例、施工组织方案、设备技术参数、企业资质、人员证书、服务承诺、质量管理制度、安全管理制度、售后服务方案（`ASSET_TYPES` 与 `ASSET_TYPE_DOCUMENT_KIND` 映射到既有 `KbDocument.kind`，不新建第二套知识库）。

## 生命周期

- 持久状态机沿用既有 `review_status`：`draft → review → approved → published`，以及 `rejected / archived`；`VALID_TRANSITIONS` 保持并扩展 `expired` 的派生态迁出规则。
- `expired` 为派生状态（按 `valid_to` 实时计算，不落库）：过期资产不能直接重新发布，必须退回草稿/归档后重新走审核；过期资料不会被自动注入项目材料包。
- 记录来源、有效期、适用行业/范围、审核人/时间、驳回原因；`declare_asset_metadata` 登记分类/行业/范围；所有跃迁写审计（`knowledge_asset.<target>`、`knowledge_asset.metadata`、`knowledge_asset.extract`）。
- 资产状态与字段通过 `asset_payload` 输出：`asset_type(_label) / lifecycle_state(_label) / expired / valid_to / industry / applicable_scope / review_state`。

## 智能推荐（`bidcraft/enterprise/recommendations.py`）

- 目标：`scoring`（按评分点）、`chapter`（按章节）、`equipment`（按技术参数）、`case`（按项目类型历史案例）。
- 复用既有 `knowledge.search_local` + `rerank_hybrid` + `material_policy.passage_verdict`；仅检索调用者可访问的企业知识库（`accessible_enterprise_ids`），跨企业隔离。
- 只返回已审核/已发布且未过期的资产；无审核状态的资产不得被提升为「企业正式事实」。
- 每条推荐固定字段（`RECOMMENDATION_FIELDS`）：`source`、`applicable_scope`、`credibility`、`trust_tier`、`valid_to`、`expired`、`lifecycle_state`、`citation`（trace/page/chunk_index/heading）、`reference_only=True`。推荐不会写入 `Fact` 台账或修改审核状态。

## 材料包与可追溯（`bidcraft/enterprise/matching.py`）

- `build_project_asset_package` 增加 `policy`、`excluded`（排除原因）、`traceability`（真实 ID/哈希/来源，`untraceable=0`）与汇总计数；按资产类型与生命周期过滤。
- `evidence.py` 补充 `asset_category / review_status / lifecycle_state` 等只读字段。

## API

| 方法 | 路径 | 权限 |
| --- | --- | --- |
| GET | `/enterprise/{id}/assets/{doc_id}/lifecycle` | member 只读 |
| POST | `/enterprise/{id}/assets/{doc_id}/lifecycle` | 企业 owner（与既有 review 状态机一致） |
| POST | `/enterprise/{id}/assets/{doc_id}/metadata` | 企业 owner |
| GET / POST | `/enterprise/{id}/assets/recommendations` | member（按 ref/target/q 推荐） |
| GET | `/projects/{ref}/enterprise/recommendations?target=&q=` | 项目成员（写审计 `enterprise.recommendations`） |
| GET / POST | `/admin/kbs/{kb_id}/assets/{doc_id}/lifecycle` 与 `/metadata` | 超管 |

## 测试

- `tests/test_enterprise_knowledge_reuse.py`：契约字段、四类目标、跨企业隔离、过期/未审核不注入、材料包可追溯、审计。
- `tests/test_enterprise_asset_lifecycle.py`：10 类分类、`expired` 实时计算不落库、过期不可直接重发、状态跃迁与审计、metadata、企业/管理端 API 权限。

## 限制与风险

- 过期判断依赖 `valid_to`（文档级与 structured 字段）；未填有效期视为长期有效但保留提示。
- 推荐为参考素材（`reference_only`），必须由编制流程引用并经人工核对。
