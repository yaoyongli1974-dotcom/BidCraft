# 00_BASELINE_AUDIT — 基线冻结与事实核验

- 任务编号：BIDCRAFT-V0.35.5-PILLOW-REPLACEMENT-POC-01
- 阶段：Stage 0（EVALUATION_ONLY）
- 执行日期：2026-12-25
- 执行分支：`security/v0355-pillow-replacement-poc`（从 `main` 创建）
- 本文件只记录事实，不做替换决策；决策见 `08_OWNER_DECISION_REPORT.md`。

## 1. Git 基线

| 项目 | 值 |
|---|---|
| 初始 `main` SHA | `b32caa3349c5fbc01938a3b3ea48eab210f907f9`（2026-12-24 10:00:31 +0800，`chore(release): v0.35.4 version bump…`） |
| 初始 `origin/main` SHA（本地远程跟踪引用） | `b32caa3349c5fbc01938a3b3ea48eab210f907f9` |
| 执行分支 | `security/v0355-pillow-replacement-poc` |
| 分支起点 HEAD | `b32caa3349c5fbc01938a3b3ea48eab210f907f9` |
| 初始工作区 | 干净（`git status --porcelain` 无输出） |
| 初始所在分支 | `security/v0355-pr30-premerge-hardening`（2a1f97e，与本次任务无关，未做修改） |

**基线漂移说明**：`git ls-remote origin refs/heads/main` 在本环境超时（github.com:443 不可达），无法在线确认远端 `main` 是否已推进；本地 `origin/main` 跟踪引用与 `main` 一致。若后续联网发现远端 main 有新提交，需重新核对基线。

**版本号**：`pyproject.toml` `version = "0.35.4"`；最新 tag `v0.35.4`。任务书称“当前版本 v0.35.5”，实际仓库版本仍为 `0.35.4`，v0.35.5 处于开发/未发布状态。本次未修改版本号。

## 2. Pillow 依赖关系

`pyproject.toml:27` 声明直接依赖：`Pillow>=11`。

`uv.lock` 固定 `pillow == 13.0.0`（`uv.lock:1080-1113`，PyPI 源 `https://pypi.org/simple`，sdist sha256 `cdcd1ba258178f7356d74170c9a81ba4eab6a5d55748bc402a5a2a6fe6be3510`）。

`uv tree --frozen` 中 pillow 的引入路径（3 条）：

```
├── pillow v13.0.0                                   # 直接依赖 (pyproject.toml:27)
├── pdfplumber v0.11.10
│   ├── pillow v13.0.0                               # 传递依赖 (pdfplumber -> pillow, pypdfium2, pdfminer.six)
└── qrcode[pil] v8.2 (extra: api)
    └── pillow v13.0.0 (extra: pil)                  # 传递依赖 (qrcode[pil] -> pillow)
```

结论：Pillow 是**直接依赖**，同时被 `pdfplumber`（PDF 文本/表格解析）和 `qrcode[pil]`（账单二维码，`[api]` extra）传递引入。

`uv export --frozen --format requirements-txt --no-emit-project --extra api --extra postgres` 共 1146 行，其中 `pillow==13.0.0` 位于第 641 行。

## 3. Docker / 部署环境引用

- `Dockerfile`（python:3.13-slim runtime 阶段）：
  - `apt-get install ... libreoffice-writer python3-uno fonts-noto-cjk poppler-utils tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng postgresql-client`
  - `uv sync --frozen --no-dev --extra api --extra postgres` → **最终运行镜像包含 Pillow 13.0.0**（直接依赖 + api extra 的 qrcode[pil] + pdfplumber）。
  - 运行时镜像不含 ImageMagick、Inkscape、rsvg-convert；LibreOffice 只装了 `libreoffice-writer`（无 Draw/Impress 组件）。
- `deploy/docker-compose.yml`：`mem_limit: 4g`、`cpus: 2`、`pids_limit: 256`、非 root uid 10001。
- `.github/workflows/ci.yml` 安全门禁（job `security-dependency-audit`，约 1026-1030 行）：
  `uv export --frozen --format requirements-txt --no-emit-project --extra api --extra postgres -o /tmp/bc-requirements.txt` → `uvx --from pip-audit pip-audit -r /tmp/bc-requirements.txt --progress-spinner off`，**无 ignore / allowlist / 豁免**。
- 未见 SBOM 生成脚本（`scripts/security/` 本次新建前为空）。

## 4. 当前 pip-audit 真实结果

命令（本地复现，2026-12-25）：

```
uv export --frozen --format requirements-txt --no-emit-project --extra api --extra postgres -o /tmp/opencode/bc-requirements-v2.txt   # rc=0, 1146 行
uvx --offline --from pip-audit pip-audit -r /tmp/opencode/bc-requirements-v2.txt --progress-spinner off
```

输出（退出码 1）：

```
Found 1 known vulnerability in 1 package
Name   Version ID              Fix Versions
------ ------- --------------- ------------
pillow 13.0.0  CVE-2026-137940
```

唯一漏洞为 pillow 13.0.0 / CVE-2026-137940（GHSA-rr9w-vmjp-9cg9），Fix Versions 为空（PyPI 无正式修复版）。

## 5. Pillow 当前安装版本与 wheel 来源

- 本地 `.venv`：`pip list` 显示 `pillow 13.0.0`，位置 `.venv/lib/python3.13/site-packages/pillow-13.0.0.dist-info`，来自 PyPI 正式发行包（uv.lock 记录的 hash 与 PyPI 一致）。
- 未安装 `cv2`、`python-magic`；系统有 `magick`/`convert` (ImageMagick 7.1.1)、`inkscape` 1.4、`soffice` (LibreOffice 26.8.3.1)、`tesseract` 5.5.0（chi_sim/eng/osd）、`pdftoppm` 25.03.0。

## 6. 现有 CVE 缓解代码及测试

- 缓解位置：`bidcraft/anonymization.py:228-275` `validate_replacement_image()`：
  - 扩展名白名单 `{png,jpg,jpeg,gif,bmp,webp}`；`MAX_IMAGE_REPLACEMENT_BYTES = 5 MiB`；`MAX_IMAGE_REPLACEMENT_PIXELS = 16_000_000`；
  - 格式白名单 `{PNG, JPEG, GIF, BMP, WEBP}`；模式白名单 `{1, L, LA, P, RGB, RGBA, CMYK, YCbCr}`（拒绝 mode I/F/TIFF）；
  - 拒绝 `MZ`/`ELF`/`#!`/`<script` 伪装；
  - Pillow `Image.open().verify()` → 重新打开读取 format/mode/width/height。
- 回归测试：
  - `tests/test_pillow_cve_2026_137940.py`：AST 检查生产代码无 `ImageMath`/`lambda_eval`/`unsafe_eval`；子进程复现当前 Pillow 13.0.0 的 `INT32_MIN % -1` SIGFPE；拒绝 TIFF/mode I；接受 PNG/JPEG；像素上限。
  - `tests/test_anonymize_images.py`、`tests/test_anonymization_security.py`、`tests/test_document_anonymize.py`、`tests/test_similarity_image.py`、`tests/test_v0353_docx_security.py`：用 Pillow 生成图片 fixture 或 `importorskip("PIL")`。
- 历史证据未修改：`docs/development/v0.35.3/release-readiness/PILLOW_CVE_2026_137940_REMEDIATION_REPORT.md`。

## 7. 所有生产调用位置（Pillow）

通过 `grep` + AST 扫描 `bidcraft/` 确认（`scripts/security/verify_no_pillow_runtime.py` 可重复生成）：

| # | 文件:行 | 函数 | 用途 | 不可信输入？ | 主进程？ | 资源限制 |
|---|---|---|---|---|---|---|
| 1 | `bidcraft/anonymization.py:243` | `validate_replacement_image()` | 人工替换图片校验：verify + format/mode/width/height | 是（HTTP 上传 multipart） | 是 | 5 MiB / 16MP / 扩展名+格式+模式白名单 |
| 2 | `bidcraft/documents/anonymize.py:977` | `_image_size()` | DOCX 内嵌图片读宽高（失败返回 0,0） | 是（上传 DOCX 内 media） | 是 | 无显式字节限制（受 DOCX 大小约束）；只读头 |
| 3 | `bidcraft/images.py:31`（模块顶层 import） | `svg_to_png_bytes()`（行 488）经 `url_resolver`（行 606） | 将 sanitize_svg 后的 SVG 子集栅格化为 PNG（DOCX/PDF 嵌入） | 是（LLM 生成/上传 SVG，先经 `sanitize_svg` 白名单） | 是 | `MAX_SVG_BYTES=200KB`，宽高 clamp 4000，字体本地 ttc |
| 4 | `bidcraft/similarity/image.py:36,73` | `perceptual_available()`、`calculate_perceptual_hash()` | dHash 感知哈希（缺失 Pillow 自动降级为仅 sha256） | 是（项目图片） | 是 | 无（hash_size 8；`Image.open` 未设像素上限） |
| 5 | `bidcraft/api/routes/billing.py:152-158` | `order_qr()` | `qrcode.make(code_url)` → PNG（qrcode[pil] 依赖 Pillow） | 否（服务端生成的 URL） | 是 | 无；缺 qrcode 时 503 |

此外无 Pillow 直接调用：`bidcraft/images.py` 的 `image_kind()`（行 281）、`placeholder_png_bytes()`（行 418）为纯标准库；`bidcraft/parsing/ocr.py` 完全不经 Pillow（直接 `tesseract <file> stdout -l chi_sim+eng --dpi 300`，`settings.ocr_timeout` 默认 120s）。

## 8. 所有测试/脚本调用位置（Pillow）

- `tests/test_pillow_cve_2026_137940.py`
- `tests/test_similarity_image.py`
- `tests/test_anonymize_images.py`
- `tests/test_anonymization_security.py`
- `tests/test_document_anonymize.py`
- `tests/test_v0353_docx_security.py`
- 脚本（非生产）：`scripts/v0353_ocr_real_accuracy.py`、`scripts/v0353_production_soak.py`、`scripts/v0350_anonymize_benchmark.py`、`scripts/v0353_ocr_environment_check.py`、`scripts/v0353_docx_security.py`

## 9. 现有图片安全限制汇总

| 限制 | 值 | 位置 |
|---|---|---|
| 上传图片大小 | 10 MiB | `bidcraft/images.py` `MAX_UPLOAD_BYTES` |
| 替换图片大小 | 5 MiB | `bidcraft/anonymization.py` `MAX_IMAGE_REPLACEMENT_BYTES` |
| 单图像素上限 | 16,000,000 | `images.MAX_PIXELS` / `MAX_IMAGE_REPLACEMENT_PIXELS` |
| 替换图片格式 | PNG/JPEG/GIF/BMP/WEBP | `ALLOWED_REPLACEMENT_IMAGE_FORMATS` |
| 替换图片模式 | 1/L/LA/P/RGB/RGBA/CMYK/YCbCr | `ALLOWED_REPLACEMENT_IMAGE_MODES` |
| SVG 大小/白名单 | 200 KiB；禁 script/外部引用 | `sanitize_svg()` |
| OCR 超时 | 默认 120s（`settings.ocr_timeout`） | `bidcraft/parsing/ocr.py` |
| 上传图标/图片数量 | 60（`MAX_IMAGES`） | `bidcraft/images.py` |

## 10. 现有图片处理行为

- **无旋转/缩放/灰度处理**：生产代码不存在图片旋转、缩放、灰度转换路径；OCR 直接由 tesseract 读取原文件（PDF 页先 `pdftoppm` 渲染为 PNG）。
- **格式识别**：`images.image_kind()` 仅用 magic bytes 判 PNG/JPEG；上传接口只依赖扩展名 + `image_kind`；替换接口用 Pillow 完整 verify。
- **尺寸读取**：仅 `documents/anonymize.py::_image_size` 用 Pillow 读宽高；`images.normalize_size` 为纯计算。
- **EXIF Orientation**：生产未读取或应用 orientation（tesseract 自身按图像数据识别）。
- **多帧 GIF**：替换接口接受 GIF，Pillow verify 通过；未遍历帧。

## 11. 可能受替换影响的模块

| 模块 | 影响点 |
|---|---|
| `bidcraft/anonymization.py` | 替换图片校验（Pillow verify → 需等价或更严格的 header/解码校验） |
| `bidcraft/api/routes/anonymization.py` | 上传路由（仅调用 `validate_replacement_image`） |
| `bidcraft/documents/anonymize.py` | DOCX 图片尺寸读取（0,0 回退语义需保持） |
| `bidcraft/images.py` | SVG→PNG 栅格化（当前依赖 Pillow ImageDraw/ImageFont；Docker 镜像只有 libreoffice-writer，无 Draw/impress、无 ImageMagick/Inkscape） |
| `bidcraft/similarity/image.py` | dHash 感知哈希（已有降级路径） |
| `bidcraft/api/routes/billing.py` | `qrcode[pil]` 生成二维码（`[api]` extra） |
| `bidcraft/parsing/ocr.py` | 无 Pillow，仅需维持 tesseract 路径 |
| `pyproject.toml` / `uv.lock` / `Dockerfile` | 依赖声明与镜像（本次未修改） |
| 测试 6 个文件 + 5 个脚本 | 使用 Pillow 生成 fixture/工具 |

## 12. 基线结论

- 基线可确认：main SHA、依赖树、调用链、pip-audit 真实结果、缓解测试全部核实。
- Pillow 是直接依赖 + 2 条传递路径（pdfplumber、qrcode[pil]）；**运行时 Docker 镜像包含 Pillow 13.0.0**。
- v0.35.5 尚未发布（pyproject 版本 0.35.4）。
- 本阶段未做任何生产代码/依赖修改；后续阶段基于此基线。

## 13. 提交证据

- 执行分支：`security/v0355-pillow-replacement-poc`（起点 `b32caa3349c5fbc01938a3b3ea48eab210f907f9`）。
- 新增交付物（未修改任何生产代码/依赖锁/CI/版本）：
  - `docs/development/v0.35.5/pillow-replacement/00–08_*.md`、`poc_results.json`
  - `poc/pillow_replacement/`（core/adapter/svg_raster/ocr_compare/run_poc + fixtures）
  - `tests/test_pillow_replacement_poc.py`
  - `scripts/security/verify_no_pillow_runtime.py`
- 提交：见本分支 HEAD（`git log -1`）；未合并、未打 Tag/Release、未部署、未修改 PR #27/#28 历史。
