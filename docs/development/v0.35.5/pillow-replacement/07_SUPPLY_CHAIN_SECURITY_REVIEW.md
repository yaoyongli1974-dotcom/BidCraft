# 07_SUPPLY_CHAIN_SECURITY_REVIEW — 依赖与供应链安全复验

- 阶段：Stage 7（EVALUATION_ONLY）
- 原则：不跳过 Pillow CVE 检查，不添加 ignore/allowlist；如实报告所有漏洞。

## 1. 当前生产依赖供应链（基线 v0.35.4，未修改）

### 1.1 Pillow 发行来源

- 版本 13.0.0，PyPI 正式发行（`https://pypi.org/simple`）；`uv.lock` 记录 sdist：
  `https://files.pythonhosted.org/packages/ce/a4/.../pillow-13.0.0.tar.gz`，sha256 `cdcd1ba258178f7356d74170c9a81ba4eab6a5d55748bc402a5a2a6fe6be3510`（以及对应 wheel 哈希，见 uv.lock:1080-1113）。
- PyPI 最新版本仍为 13.0.0（`https://pypi.org/pypi/pillow/json` 查询，2026-12-25，82 wheels，未 yanked）。**无包含修复的正式发行**。
- 上游修复已合并主分支但未发版 → 按任务书不得认定为正式修复版本。

### 1.2 全部漏洞扫描（`pip-audit` 真实执行）

命令同 CI：`uv export --frozen --format requirements-txt --no-emit-project --extra api --extra postgres -o /tmp/opencode/bc-requirements-v2.txt` → `uvx --offline --from pip-audit pip-audit -r /tmp/opencode/bc-requirements-v2.txt --progress-spinner off`

退出码 1，输出：

```
Found 1 known vulnerability in 1 package
Name   Version ID              Fix Versions
------ ------- --------------- ------------
pillow 13.0.0  CVE-2026-137940
```

- 唯一漏洞：`pillow 13.0.0 / CVE-2026-137940`（GHSA-rr9w-vmjp-9cg9），无修复版本。
- 无 ignore/allowlist/过滤；其他依赖未报 CVE。
- CI 门禁（`.github/workflows/ci.yml` security-dependency-audit）保持原样，本次未改。

### 1.3 依赖树与传递依赖

- 80 个 lock package 条目；`uv export` 1146 行（含哈希/平台标记）。
- 关键 native 包：`pillow 13.0.0`（bundled libjpeg/zlib/libwebp 等）、`cryptography 51.0.1`、`pydantic-core 2.50.5`、`lxml 6.2.1`、`pypdfium2 5.15.2`、`charset-normalizer 3.5.2`、`cffi 2.1.1`、`psycopg[binary]`。
- Pillow 引入路径 3 条：直接 `Pillow>=11`；`pdfplumber 0.11.10 → Pillow>=12.2.0`；`qrcode[pil] 8.2 → pillow (extra pil)`。
- 维护状态：Pillow 活跃；pdfplumber 依赖 Pillow 是移除 Pillow 的硬约束（需另处理）。

### 1.4 候选依赖调查（PyPI 元数据，2026-12-25）

| 候选 | 最新版本 | 依赖 | wheels | 状态 |
|---|---|---|---|---|
| `opencv-python-headless` | 5.1.0.95 | numpy>=2 | 9 | 未 yanked；大型 native（bundled codecs） |
| `python-magic` | 0.4.27 | 无（需系统 libmagic） | 1 | 仅 MIME |
| `qrcode` | 8.3.1 | `pillow>=9.1.0` 仅 extra `pil`；`pypng` 仅 extra `png` | 1 | 改 `qrcode[png]` 可避免 Pillow |
| `librsvg2-bin`（apt） | — | cairo/pango | — | 需在镜像 apt 安装；无 Python 包 |
| ImageMagick 7.1.1（本机）/ Inkscape 1.4（本机） | — | 系统包 | — | 镜像未安装；apt CVE 需扫描 |
| `cairosvg` | （未查/未测） | cairo/pango | — | 不推荐（未验证） |
| `PyMuPDF 2.3` | — | networkx/numpy/onnxruntime | 5 | 重依赖，不推荐 |

未执行 pypi 漏洞数据库查询这些候选（pip-audit 只能审计已安装）。**若正式迁移，必须对新增依赖执行 pip-audit 与镜像 CVE 扫描。**

### 1.5 SBOM 变化

- 现状仓库**无 SBOM 生成流程**（`scripts/security/` 本次新建前为空；CI 无 SBOM job）。
- 本次未生成生产 SBOM；仅输出上游需求清单（`uv export`，1146 行）与 80 个 lock 条目统计。
- **SBOM 对比缺失**：无基线 SBOM，无法做“移除前后 SBOM diff”。列为缺口（建议正式迁移时加 CycloneDX/Syft 步骤）。

### 1.6 Docker 系统包依赖

- 现有 apt：`libreoffice-writer python3-uno fonts-noto-cjk poppler-utils tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng postgresql-client`。
- 现有运行镜像包含 Pillow 13.0.0（经 uv sync）。
- 候选需新增：`librsvg2-bin`（推荐，用于 SVG→PNG）——其 CVE 状态和镜像扫描本次未执行。
- 现有 CI 无容器镜像漏洞扫描（Trivy/Grype 等）。

## 2. 移除 Pillow 后的供应链变化评估（假设，本次未执行）

| 项 | 变化 |
|---|---|
| Python 依赖 | 移除 pillow（直接）+ qrcode→pillow；**pdfplumber→pillow 仍存在**，需处理（升级/替换/裁剪）方可声称“无 Pillow” |
| 新增 Python 依赖 | `qrcode[png] → pypng`（纯 Python）；若选 OpenCV 则 `opencv-python-headless` + numpy（大 native 面） |
| 新增系统包 | `librsvg2-bin`（及可能的 cairo/pango 依赖）；若选 ImageMagick 则 `imagemagick`（含 ghostscript 等） |
| CVE 可见性 | Pillow CVE 消失，但新增 librsvg/OpenCV/ImageMagick 自身 CVE 需跟踪；pip-audit 覆盖 Python 包，系统包需镜像扫描 |
| 漏洞结论 | 只有实际改动锁文件 + 重建镜像 + 重跑 pip-audit（含新增依赖）后才能判定“供应链改善”；**当前不可声称改善** |

## 3. 强制要求核对

| 要求 | 状态 |
|---|---|
| pip-audit 完整执行 | 已执行（退出码 1，仅 Pillow CVE） |
| 不跳过 Pillow CVE 检查 | 未加 ignore/allowlist，未过滤 |
| 若 Pillow 完全移除需依赖树+SBOM+最终容器证明 | 未执行（不可声称已移除） |
| 其他依赖漏洞如实报告 | 无其他漏洞被掩盖 |
| 替代依赖引入新高危漏洞时不得判定可迁移 | 未审计候选依赖（未安装在生产/候选 venv 的 OpenCV/ImageMagick 等）→ 不能判定可迁移 |

## 4. 结论

- 现状：**Pillow 13.0.0 / CVE-2026-137940 仍未修复**，pip-audit 真实失败；镜像含 Pillow；无 SBOM 基线。
- 替代候选供应链未完成审计（OpenCV/librsvg/ImageMagick 未安装、未跑 pip-audit、未做镜像扫描）；pdfplumber→pillow 传递依赖未处理。
- 因此本专项不能给出“供应链安全已改善”的结论；正式迁移必须重新执行 pip-audit、新增依赖审计、SBOM 生成/对比与镜像 CVE 扫描。
