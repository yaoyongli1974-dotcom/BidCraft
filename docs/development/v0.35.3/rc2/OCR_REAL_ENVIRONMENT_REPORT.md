# OCR 真实环境与中文图片脱敏验证报告（OCR_REAL_ENVIRONMENT_REPORT）

日期：2026-12-19　提交：`0153ac7`

## 1. 生产镜像与本地环境

| 项目 | 事实 |
|---|---|
| Dockerfile（仓库根 `Dockerfile`） | 第 31 行 `apt-get install … poppler-utils tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng`；`USER bidcraft`（第 52 行）；`HEALTHCHECK`（第 59 行） |
| compose Dockerfile 路径 | `deploy/docker-compose.yml` 使用 `image: bidcraft:0.35.3`（预构建镜像，注释写明 `docker build -t bidcraft:0.35.3 .`） |
| 本地环境 | 本轮通过 `apt-get install tesseract-ocr tesseract-ocr-chi-sim` 安装：tesseract **5.5.0**，语言包 `chi_sim`、`eng`、`osd` |
| 默认语言配置 | `config.ocr_languages` 默认 `chi_sim+eng`（env `BIDCRAFT_OCR_LANGS`） |
| 超时 / 异常 | `config.ocr_timeout=120s`、`ocr_max_pages=100`；`ocr.OcrError/OcrUnavailable` 被 `_scan_images` 抓取 → `ocr_status=failed/unchecked`（不是 passed） |

## 2. 环境检查脚本实测

```
.venv/bin/python scripts/v0353_ocr_environment_check.py --json
```

`summary`: `pass=5, blocked=0, fail=0, overall="PASS", tesseract_installed=true, chinese_language_pack="PASS"`

| 检查项 | 结果 | 关键输出 |
|---|---|---|
| `ocr_engine` | PASS | tesseract 5.5.0，`chi_sim/eng/osd` |
| `real_image_ocr` | PASS | 真实 OCR 合成中文证书图：识别到「资质证书」「某某科技有限公司」「证书编号」 |
| `timeout_handling` | PASS | 挂起子进程在 0.5s 超时抛 `OcrError` |
| `error_handling` | PASS | 缺引擎 / 非零退出 / 缺二进制均正确抛错 |
| `unchecked_and_manual_replace_flow` | PASS | 扫描→确认→替换图片（非法替换 400）→ apply 状态 `applied`、`apply_passed=true`、`residual=0`、替换图片数 1、原文件 SHA 不变、脱敏媒体与替换图一致 |

（v0.35.3 初始基线中无 tesseract 时该脚本报 `BLOCKED`，本机安装后首次取得真实 PASS。）

## 3. 真实 OCR 中文图片敏感信息识别实测（`scripts/v0353_ocr_real_accuracy.py`）

合成图片（无客户隐私），真实 tesseract + chi_sim：

| 样例 | 期望敏感信息 | 是否识别 | 说明 |
|---|---|---|---|
| company_name | 星河智联科技有限公司 | ✅ | 「投标人：星河智联科技有限公司」 |
| person_name | 林若川 | ❌ | 引擎误识为「林若咱」（生僻字，真实 OCR 局限） |
| phone | 13800138000 | ✅ | |
| address | 北京市海淀区中关村大街27号 | ✅ | |
| duplicate_company | 星河智联科技有限公司 | ✅ | 与地址同图重复出现 |
| logo_hint | 星河智联科技有限公司（LOGO 字样） | ✅ | |

汇总：`sensitive_expected=6, recognized=5, recall=0.833`（门槛 ≥0.8）；耗时 3.17s；语言 `chi_sim, eng`。

### DOCX 图片脱敏闭环（真实 API 全链路）

1. 生成含 1 张中文图片（「星河智联科技有限公司 / 联系电话：13800138000」）的 DOCX，原 SHA256 记录；
2. `POST /projects/{ref}/anonymization/scan` → `images[0].ocr_status == "ok"`，OCR 命中公司名与手机号（`ocr_hit_company=true, ocr_hit_phone=true`）；
3. 确认高风险 finding → `POST .../images/replace` 上传干净 PNG（`replaced_images=1`）；
4. `POST .../apply` → `status=applied, passed=true, residual=[]`，生成 `sanitized_sha256`（`cf4ca542…`），原文件 SHA 不变（`source_sha_unchanged=true`）。

## 4. 测试

* `tests/test_ocr_real_environment.py`（2 passed）：环境检查脚本结构化输出；真实 OCR recall ≥ 0.8 且 DOCX 全链路断言（有 tesseract 时执行，无则 skip 并写明 BLOCKED 原因）。
* 既有 `tests/test_anonymize_images.py`（8）、`tests/test_anonymization_security.py`（10）、`tests/test_anonymization_async.py`（6）在 OCR 可用环境下全部通过（见 TEST_REPORT）。

## 5. 结论与风险

* OCR 是暗标产品能力的正式组成部分：生产镜像（Dockerfile）包含 tesseract + chi_sim；本地真实引擎验证通过。
* 风险：生僻中文人名 OCR 可能误识（实测 1/6）；由于系统设计为「图片文字只走人工确认/替换闭环，不自动遮盖」，OCR 漏检的图片仍会在 `ocr_status=ok` 而无 finding 时被视为已检查——建议后续在模型/词典层增强（本轮不修改，登记 P2）。
* 未在真实 Docker 镜像内复跑 OCR（本地直接执行同版本 tesseract）；CI Docker job 构建镜像并检查（见 CI_EVIDENCE_REPORT）。
