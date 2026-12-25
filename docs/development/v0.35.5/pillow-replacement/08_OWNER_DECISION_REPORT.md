# 08_OWNER_DECISION_REPORT — 架构迁移决策报告

- 阶段：Stage 8（EVALUATION_ONLY）
- 专项：BIDCRAFT-V0.35.5-PILLOW-REPLACEMENT-POC-01
- 依据：`00`–`07` 报告、`poc_results.json`、`tests/test_pillow_replacement_poc.py`、`scripts/security/verify_no_pillow_runtime.py`

## 1. 最终结论（四选一）

### **`REPLACEMENT_BLOCKED`**

理由（满足“BLOCKED”定义：关键证据缺失、资源限制不可靠、兼容性无法证明或安全性不达标）：

1. **SVG 栅格化在生产镜像内无可行替代**：`bidcraft/images.py::svg_to_png_bytes()` 依赖 Pillow 的 ImageDraw/ImageFont；目标镜像只有 `libreoffice-writer`（实测无法导出 PNG：`no export filter` / `SfxBaseModel::impl_store Parameter 0x81a`），且无 Inkscape/ImageMagick/rsvg-convert。本机用 Inkscape/ImageMagick 可栅格化，但镜像内方案未验证（Docker 构建因网络超时未完成）。需负责人授权新增系统包（`librsvg2-bin` 等）后才能证明可行。
2. **`pdfplumber 0.11.10` 硬依赖 `Pillow>=12.2.0`**（uv.lock 确认）：仅移除 `pyproject` 的 `Pillow>=11` 无法消除 Pillow（uv tree 仍有 pdfplumber→pillow 路径）。升级/替换/裁剪 PDF 解析后端尚未评估，属于未解决的硬阻塞。
3. **资源限制未完全证明**：并发信号量与内存 rlimit 未在 POC 落实；Docker 独立镜像构建/启动/健康检查未完成（环境网络阻断）；SBOM 基线不存在，无法做依赖 diff。
4. 其余能力（头解析校验、像素/字节上限、格式/模式白名单）已证明可行且更严格（29/30 一致 + 1 更严格）；OCR 无 Pillow 依赖（与现状一致）；感知哈希可降级。

> 注意：这不是“方案不可能”，而是**当前证据不足以支持正式迁移**，且存在两处需负责人决策/额外工作才能解除的阻塞（SVG 渲染包、pdfplumber 依赖）。

## 2. 是否建议移除 Pillow

**暂不建议**在 v0.35.5/v0.35.4 立即移除。建议先解决第 1 节的阻塞项并获取负责人授权，再按迁移任务书推进。CVE-2026-137940 **未修复**，pip-audit **仍失败**，现有缓解（`anonymization.py` 白名单/模式限制/verify 等）**继续有效**。

## 3. 推荐替代组件（若解除阻塞后）

| 能力 | 推荐 | 备选 | 不推荐 |
|---|---|---|---|
| M1/M3 格式/尺寸/模式/预算（C1、C2） | 纯 stdlib 受限头解析（POC `core.py`） | — | MIME/libmagic（不判完整性） |
| M2 完整性 | stdlib 头/CRC 校验（与 Pillow `verify()` 强度接近）+ 可选受控解码 | ImageMagick 子进程深校验 | Tesseract 当校验器 |
| M4 SVG→PNG（C3） | `librsvg2-bin`（`rsvg-convert`，无 JS、小）+ 现有 Noto CJK 字体 | ImageMagick（需 apt + policy/资源限制） | LibreOffice Writer（无 PNG 导出）；Inkscape（重） |
| M5 感知哈希（C4） | 接受降级 sha256-only（现状已有） | OpenCV（cvtColor+resize，需预算） | imageio（依赖 Pillow） |
| M6 二维码（C5） | `qrcode[png]`（pypng 纯 Python） | 前端生成 | 保留 `qrcode[pil]` |
| OCR | 维持 tesseract 直读（现状，无 Pillow） | ImageMagick 预处理（需修 GIF 退化，见 05） | 引入 Pillow 前处理 |

## 4. 每个 Pillow 调用点的替代映射

| # | 调用点 | 替代 | 状态 |
|---|---|---|---|
| C1 | `bidcraft/anonymization.py:243 validate_replacement_image` | `core.validate_image`（header + PNG CRC + 白名单 + 预算） | **可行**（26/27 后被 30 fixture 复测 29/30 一致，1 更严格）；JPEG 熵数据无解码校验（与 Pillow verify 同级） |
| C2 | `bidcraft/documents/anonymize.py:977 _image_size` | `core.parse_image` | **可行**；TIFF 尺寸退化为 (0,0)（差异需记录） |
| C3 | `bidcraft/images.py:488 svg_to_png_bytes` | `librsvg2-bin` / ImageMagick / Inkscape | **BLOCKED**（生产镜像无渲染器；需新增 apt 包 + 镜像验证） |
| C4 | `bidcraft/similarity/image.py:73 calculate_perceptual_hash` | 降级 sha256-only 或 OpenCV | **部分可行**；dHash 保留需新增解码依赖 |
| C5 | `bidcraft/api/routes/billing.py:152 order_qr` | `qrcode[png]`（改动 pyproject extra） | **可行**（本次未改） |

## 5. 功能兼容性差异

- TIFF 尺寸读取由 Pillow 可读 → 头解析返回 (0,0)（仅 DOCX 脱敏报告字段）。
- Invalid PNG CRC：POC 比 Pillow 更严格（POC 拒绝）→ 更安全，无弱化。
- PNG 16-bit/非常规模式、GIF 多帧内容、WebP 动画：POC 未完整覆盖，需补充边界/ fuzz。
- EXIF Orientation：生产原本不读取，替代亦不改变行为；POC 提供可选读取。
- SVG 渲染外观：Pillow ImageDraw 与 librsvg/ImageMagick 在字体度量/换行/描边上会有视觉差异。实测 800×450 本地示意图：Inkscape 与 ImageMagick 输出逐像素一致，但与 Pillow 约 3.1% 像素不同（差异集中在文字/描边度量 bbox 36,24–763,397）；标题区深色像素 Pillow 637 vs Inkscape/IM 588 → 文字渲染略有差异（可接受但需记录）。

## 6. OCR 效果差异（SYNTHETIC_ONLY）

- 生产 OCR 已无 Pillow；候选预处理（ImageMagick）在 10 个合成样本上平均 CER 与直读持平（0.4102）。
- 候选引入 1 处退化：多帧 GIF 预处理输出空文本（需 `[0]` 或跳过）；复杂背景改善（`ocr_bg` CER 1.0→0.0）。
- 倾斜/小字为既有缺口；**真实语料缺失**（未验证真实客户语料）。

## 7. 资源预算差异

| 项 | 现状 | 候选 | 差异 |
|---|---|---|---|
| 字节上限 | 5 MiB（替换）/10 MiB（上传） | 同值 | 无 |
| 像素上限 | 16M | 同值 | 无 |
| 解码时间 | 无显式（同步 verify）；OCR 120s | 头解析 <0.1ms；外部 SVG 30s；OCR 120s | 未增加 |
| 并发/内存 | compose cpus=2, pids=256, mem=4g | `max_concurrent=2`（未实现+未测）；外部进程未设 rlimit | **未证** |
| 子进程 | OCR 已有 timeout | 新增 SVG 子进程 timeout + 隔离 HOME/TMPDIR | 需在迁移中验证 |

## 8. 依赖体积差异（预估）

- 移除 Pillow wheel（~5 MB 下载 / 解压更大，带 bundled image libs）→ 减少。
- 新增 `librsvg2-bin` + 可能 cairo/pango（镜像需 apt 验证）→ 小幅增加；`pypng` 极轻。
- 若选 OpenCV：+50–90 MB，不建议。

## 9. CVE 风险变化

- 不变项：CVE-2026-137940 未修复；移除 Pillow 后可由 pip-audit 消除，但需先解决 pdfplumber 传递依赖（否则 Pillow 仍在 lock/镜像，pip-audit 仍报 CVE）。
- 新增风险：librsvg/ImageMagick/OpenCV 自身 CVE；当前 CI 无镜像漏洞扫描；无 SBOM 基线 → 迁移后需补扫描与 SBOM 对比。

## 10. Docker 部署影响

- 需修改 Dockerfile 增加 SVG 渲染器（推荐 `librsvg2-bin`），并确认 CJK 字体（镜像已有 fonts-noto-cjk）。
- 需移除 `qrcode[pil]` extra（改 `qrcode[png]`），并处理 pdfplumber 依赖。
- 本次未构建/启动镜像（环境网络阻断）→ 部署验证缺失。

## 11. 迁移工作量（估算）

| 工作 | 规模 |
|---|---|
| C1/C2 头解析接入 + 测试/fuzz | 中（~1–2 天；POC 已有基础） |
| C3 SVG 渲染器接入 + 镜像改动 + 视觉比对 | 中（1–2 天 + 构建验证） |
| C4 dHash 方案（降级或 OpenCV） | 小–中 |
| C5 qrcode extra 改动 | 小 |
| pdfplumber 依赖处理（升级/替换） | **大且未评估**（决定性） |
| 测试 fixture 去 Pillow 化（6 文件 + 5 脚本） | 中 |
| 镜像/供应链验证（pip-audit、SBOM、镜像扫描、Docker 构建启动） | 中 |
| 回归全量（OCI/API/OCR/安全测试） | 中 |

## 12. 回滚方案

- 所有 POC 位于 `poc/`（生产未导入）；文档在 `docs/development/v0.35.5/pillow-replacement/`；测试 `tests/test_pillow_replacement_poc.py`；脚本 `scripts/security/verify_no_pillow_runtime.py`。**生产代码/依赖锁/镜像均未改**，无需回滚。
- 正式迁移时回滚 = 还原 `pyproject.toml`/`uv.lock`/`Dockerfile` 与适配层开关（建议保留 `ImageProcessor` 接口，可切回 Pillow adapter）。

## 13. 尚未解决的风险

- P0：CVE-2026-137940 未修复（依赖层，非本专项解决）。
- P1：SVG 栅格化在目标镜像无可用实现（需负责人授权新增系统包）。
- P1：`pdfplumber→pillow` 传递依赖未处理，无法真正移除 Pillow。
- P1：Docker 构建/启动/健康检查未完成验证（环境网络）。
- P2：感知哈希降级影响；TIFF 尺寸退化；GIF/16-bit/多帧覆盖不足；并发与内存预算未证；无 SBOM 基线；真实 OCR 语料缺失；新增系统包 CVE 未审。

## 14. 是否需要负责人额外决策

**是**。需要明确授权/决定：

1. 是否允许在正式迁移任务中修改 `Dockerfile` 新增 `librsvg2-bin`（或 ImageMagick）。
2. 如何处理 `pdfplumber` 的 Pillow 传递依赖（升级到不依赖 Pillow 的版本 / 替换解析后端 / 其他）。
3. 是否接受感知哈希降级（sha256-only）或必须保留 dHash（决定是否引入 OpenCV/ImageMagick）。
4. 是否接受“头解析 + 结构/CRC 校验”代替 Pillow `verify()`（不再做像素解码）这一语义差异。
5. 是否接受 TIFF 尺寸读取退化等兼容差异。
6. 正式迁移前是否要求补充：真实 OCR 语料、SBOM、镜像 CVE 扫描、Docker 构建启动验证。

---

## 专项最终状态（九选一）

### **`BLOCKED`**

- 说明：评估与隔离 POC 已完成并固化了有效证据（头解析校验在 30 fixture 上 29/30 一致 + 1 更严格；OCR 合成对照完成；无 Pillow venv 测试通过；pip-audit 如实报告），但**关键验证未完成**：SVG 栅格化在目标镜像不可用、pdfplumber 传递依赖未解决、Docker 构建/启动验证因环境网络未完成、并发/内存预算与 SBOM 基线缺失。
- **本状态不代表 Pillow 已从正式生产依赖移除，不代表 CVE-2026-137940 已关闭，不代表可以发布 v0.35.5。**

## 后续授权

- 需要正式迁移专项任务书（在负责人解除上述 BLOCKED 项后）。
- 需要负责人确认兼容性限制（TIFF 尺寸、无像素解码、感知哈希降级、SVG 渲染外观差异）。
- 建议继续保留 Pillow（现状）直至上述阻塞解除；现有 CVE 缓解保持有效。
- 未修复依赖漏洞：`pillow 13.0.0 / CVE-2026-137940` 仍存在，pip-audit 仍失败。
- 是否允许进入下一阶段：**待负责人授权，当前不允许进入正式迁移。**
