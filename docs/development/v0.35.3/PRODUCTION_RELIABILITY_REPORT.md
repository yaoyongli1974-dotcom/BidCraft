# v0.35.3 生产可靠性报告（PRODUCTION_RELIABILITY_REPORT）

日期：2026-12-18
分支：`feat/v0.35.0-competitive-upgrade`

## 1. 7.1 OCR 真实环境验证

脚本：`scripts/v0353_ocr_environment_check.py`（不使用 mock OCR 结果；环境缺失明确 BLOCKED）

```
.venv/bin/python scripts/v0353_ocr_environment_check.py --json   → rc=0
summary: pass=3, blocked=2, fail=0, overall="BLOCKED",
         tesseract_installed=false, chinese_language_pack="BLOCKED"
```

| 检查 | 状态 | 证据 |
|---|---|---|
| `ocr_engine` | **BLOCKED** | 未找到 tesseract 可执行文件（`shutil.which("tesseract")` 为空） |
| `real_image_ocr` | **BLOCKED** | 未真实执行（`executed=false`，不伪造 OCR 文本） |
| `timeout_handling` | PASS | 挂起子进程 → `OcrError` at 0.5s（实测 elapsed 0.502s） |
| `error_handling` | PASS | 引擎缺失 / 非零退出 / 二进制缺失均映射为明确错误，不视为通过 |
| `unchecked_and_manual_replace_flow` | PASS | 见下 |

`unchecked_and_manual_replace_flow`（真实 DOCX 经 Service 层）：
- scan → `images_unchecked=1`，`unchecked` 记录 1 条（OCR 不可用时绝不视为通过）
- 非法替换（伪装 MZ 的 .png）→ 400 拒绝
- 合法 PNG 替换 → `requires_image_replacement=true`、`replacement_recorded=true`
- 确认 3 条 → `apply_status=applied`、`apply_passed=true`、`replaced_images_count=1`、`residual=0`
  - 注：修复前该步必失败（`RuntimeError: 替换图片后 DOCX 缺少媒体部件：image1.png`）——本轮修复见 commit a43bcf7 与 P1_REMEDIATION_REPORT §4
- standalone 同口径替换 → `sanitized_media_matches_replacement=true`、`source_sha_unchanged=true`

**结论：OCR 引擎缺失 → BLOCKED（如实报告，不计为通过）。要求：部署镜像安装 `tesseract-ocr` + `tesseract-ocr-chi-sim` 后复跑该脚本，预期 `overall=PASS`。**

## 2. 7.2 大文件与多 Worker 压力测试（实测，非估算）

脚本：`scripts/v0353_production_soak.py`（SQLite 腿；支持 `--pg` 真实 PostgreSQL 腿）

```
.venv/bin/python scripts/v0353_production_soak.py --json → rc=0
summary.ok = true; checks (13/13 true): many_images, multipage_pdf, concurrency,
  worker_crash, lease_expiry, job_retry, max_attempts, duplicate_submit, cancel,
  storage_failure, size_limit, large_files, consistency
```

### 大文件（SQLite 实测）

| 文件 | 大小 | 图片 | scan | apply | 质检 | 合计 | 峰值 RSS | source_sha 不变 | 脱敏件生成 |
|---|---|---|---|---|---|---|---|---|---|
| soak-10mb.docx | 9.43 MB | 8 | 0.040 s | 0.295 s | 0.091 s | 0.377 s | 131.3 MB | ✓ | ✓ |
| soak-30mb.docx | 29.40 MB | 25 | 0.073 s | 0.763 s | 0.208 s | 0.867 s | 207.9 MB | ✓ | ✓ |
| soak-50mb.docx | 49.37 MB | 42 | 0.135 s | 1.351 s | — | 1.539 s | — | ✓ | ✓ |
| soak-multi-images.docx | 28.23 MB | 24 | 0.074 s | 0.813 s | — | 0.918 s | 391.4 MB | ✓ | ✓ |

- 大文件耗时：mean 0.928 s，P95 1.539 s，min 0.377 s，max 1.539 s
- 峰值 RSS（整轮）：391.4 MB
- 所有大文件 scan 发现的 `images_unchecked == images`（无 OCR 环境）→ `passed=false`，如实为未通过；`residual=0`，脱敏副本生成成功。
- 250 页等未要求；多页 PDF：40 页请求/40 页测出，`text_chars=17311`，soffice 导出 1.118 s，pdfplumber 解析 0.563 s。

### 并发与故障

| 检查 | 实测 |
|---|---|
| concurrency 2/4/8 workers | 2/2, 4/4, 8/8 成功；总 14/14 = 100%；成功率 1.0，失败率 0.0；队列等待 P95 0.14/0.41/0.95 s；任务耗时 P95 0.21/0.51/1.04 s；retries 0 |
| worker 中断（SIGKILL） | exitcode -9；reaper 重新入队；最终 done；attempts=2 |
| lease 过期 | fencing token 清空/新 token；旧 owner 被 fencing 拒绝；任务 done |
| job 重试 | 注入失败 → failed attempts=1 |
| max_attempts | queued→queued→failed at 3 |
| 重复提交 | 409；仅 1 个 anon 任务 |
| 任务取消 | cancelled，从未被认领，无产物 |
| 存储异常 | 500，status failed，无残留，原文件不变 |
| 体积上限 | >50MB → 413（anonymization 与 delivery_qa 上限均保持 50MB，未放宽） |
| 一致性与孤儿文件 | orphan files = 0；referenced 32 / missing 0；DB↔FS 一致 |

### PostgreSQL 腿（`--pg`，真实 PostgreSQL 17）
子代理实测：SQLite 检查 true + PG 腿 `PASS`（dialect=postgresql，4 jobs / 2 workers，succeeded 4/4）。本轮未修改 50MB 上限或任何安全限制。

## 3. 7.3 DOCX 安全测试

脚本：`scripts/v0353_docx_security.py` + `tests/test_v0353_docx_security.py`（14 项 passed）

```
.venv/bin/python scripts/v0353_docx_security.py --json → rc=0; summary.ok=true
per_sample (9/9 ok): zip_bomb, malformed_xml, oversized_image, bad_relationships,
  path_traversal, embedded_object, corrupt_docx, deep_xml, entity_dtd
dedicated (6/6 ok): no_out_of_bounds_write, xml_entity_defense, zip_bomb_loader_guard,
  zip_bomb_anonymize_path, external_relationship_not_read, oversized_image_handling
metrics: peak_rss 676 MB; slowest scan zip_bomb 0.113 s; max scan RSS delta 119.2 MB
```
要点：
- `parse_docx_part_xml` 拒绝 `<!DOCTYPE/<!ENTITY`（`ET.ParseError`），扫描记为 `xml_unreadable`；
- ZIP bomb >512MB 声明在 `load_document` 被 `OversizedUploadError` 拦截；64MB bomb 会被 `scan_docx`
  实际解压（RSS Δ 119.2MB，耗时 0.113s，有界），如实记录不称「blocked」；
- 外部 `file://` / 绝对路径关系：真实探针确认 `/etc/passwd`、`/etc/shadow` 从未被打开；
- path traversal 成员不逃逸；所有样本原文件字节不变；无临时目录泄漏。

## 4. 尚未关闭的风险

1. **OCR 引擎未安装**（BLOCKED）：本机无 Tesseract/chi_sim。影响：真实图片内文字 OCR 识别与
   自动遮盖未实测；需在含 Tesseract 的镜像复跑 `v0353_ocr_environment_check.py`。
2. **soak 在本机（容器/单机 SQLite + docker PG）执行**：非生产集群压测；数字为实测但需在生产
   形态复验队列/磁盘。
3. **PDF 候选非确定**（见 FINAL_DELIVERY_EVIDENCE_REPORT §5）。
4. 真实客户样本缺失（见 FINAL_DELIVERY_EVIDENCE_REPORT §5）。
