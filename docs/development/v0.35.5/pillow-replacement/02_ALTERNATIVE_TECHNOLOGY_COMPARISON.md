# 02_ALTERNATIVE_TECHNOLOGY_COMPARISON — 替代技术路线比较

- 阶段：Stage 2（EVALUATION_ONLY）
- 目的：比较移除 Pillow 后各类能力的候选技术路线；不预设 OpenCV 为最终方案。

## 0. 需要覆盖的能力单元（来自 01 盘点）

| 能力 | 生产点 | 要求 |
|---|---|---|
| M1 头解析/格式/尺寸/模式 | C1 替换校验、C2 DOCX 尺寸 | 必须能拒绝伪造/截断/超限，不分配像素内存 |
| M2 完整性/解码校验 | C1 `verify()` 等价 | 需能发现损坏结构与异常文件（不能只看 MIME） |
| M3 模式/像素预算 | C1/C4 | 拒绝非白名单模式与 >16M 像素 |
| M4 SVG→PNG（含 CJK 文本） | C3 | 实时请求路径，≤200KB SVG，输出 PNG |
| M5 感知哈希（dHash） | C4 | 灰度+缩放；可降级 sha256 |
| M6 二维码 PNG | C5 | 纯编码，无不可信输入 |

## 1. 候选路线逐项评估

### A. OpenCV（`opencv-python-headless` 5.1.0.95，PyPI 9 wheels，未 yanked）

- 可用 API：`cv2.imdecode`、`cv2.imencode`、`cv2.cvtColor`、`cv2.resize`、`cv2.rotate`；`cv2.imdecode` 对 `IMREAD_IGNORE_ORIENTATION` 可控制 EXIF 方向。
- 格式支持（需实测确认，本次环境未安装 cv2，无法本地跑）：PNG/JPEG/BMP/WebP/GIF 解码依赖 bundled `libpng/libjpeg/libwebp`；**GIF 多帧支持取决于 OpenCV 构建（通常只解首帧）**；CMYK JPEG 需 `IMREAD_COLOR` 转换；透明通道为 BGRA。
- 安全风险：OpenCV 自身为大型 C++ 原生库（codecs 多为 bundled 第三方库，其 CVE 可见性依赖 wheel 发布节奏），攻击面显著大于 Pillow；像素上限仍需自行在 `imdecode` 前检查头（否则解码炸弹直接进内存）。
- 体积：wheel 约 50–90 MB（headless），并引入 numpy≥2（本环境已有 numpy 2.4.6）。
- 依赖：`opencv-python-headless` → numpy；无 Pillow 传递依赖。
- 对 M4（SVG）无支持（cv2 不渲染 SVG）——仍需另一方案（本机 Pillow 是唯一在镜像内已有能力）。
- 结论：M1/M3 不适合（仍要头解析）；M2 可替代 `verify()` 的“真实解码”；M5 合适；M4 不能解决；新增原生攻击面最大。

### B. 轻量文件签名检测（stdlib / `python-magic` / libmagic）

- stdlib 签名：只需 `startswith` magic bytes（PNG `89 50 4E 47 0D 0A 1A 0A`、JPEG `FF D8 FF`、GIF87/89、BMP `BM`、WEBP `RIFF..WEBP`），与 `images.image_kind()` 现有实现一致。
- `python-magic` 0.4.27（PyPI 有 wheel）/ 系统 libmagic：仅 MIME 判定；**不能证明完整性**（截断 PNG 的 MIME 仍为 image/png）；libmagic 是 native 库，存在 CVE 历史与版本更新负担；且生产镜像未安装 `file` 包/libmagic。
- 用途：只能作为“格式识别”层，不能替代 `verify()` 或尺寸读取。
- 结论：**禁止**用 MIME 检测替代完整性校验（任务书明确）。stdlib 签名可作为 M1 的第一步。

### C. 专用元数据/头解析（自带受限解析器）

- 可否仅用有限字节读取 PNG/JPEG/GIF/BMP/WEBP 尺寸：**可以**——已实现 POC `poc/pillow_replacement/core.py`（27 个 fixture：26 与生产一致，1 更严格；最大 0.021 ms/fixture；全部边界/异常输入拒绝）。
- 异常输入：空文件、纯文本、可执行伪装（MZ/ELF/`#!`/`<script`）、伪造 PNG 头截断、损坏 CRC、超大声明尺寸（20000×20000）、声明像素超限 → 均稳定返回 reason_code，未抛出底库异常。
- EXIF Orientation：POC 实现有界 IFD 遍历（读取 Orientation tag，损坏 EXIF 返回 None）。
- 自研维护成本：需持续维护 5 种格式的边界/规范一致性；必须提供边界测试与 fuzz（本次已提供边界测试；fuzz 列为后续门禁）。
- 缺口：**不做像素解码** → 无法发现“头部合法但数据损坏/压缩流非法”的文件（Pillow `verify()` 也不做全解码，只校验结构/CRC；POC 的 PNG CRC 校验比 Pillow 更严格，但 JPEG 未校验熵编码数据）。要完整替代 `verify()` 需加受控解码（外部工具/OpenCV）或接受当前强度。
- 结论：M1/M3 最合适；M2 需补受控解码或说明风险接受；M5 需解码器补充。

### D. Tesseract 直接输入

- 生产现状：`ocr_image()` 已直接 `tesseract <file> stdout -l chi_sim+eng --dpi 300`；`dd` 前由 `pdftoppm` 把 PDF 页渲染为 PNG（poppler 已是镜像依赖）；**不经 Pillow**。
- Tesseract 自身可读 PNG/JPEG/TIFF/BMP 等（由 Leptonica 支持），可承担部分解码，但不是同步/异步可控的校验接口；对畸形图片的资源消耗**不可控**（没有像素/时间预算，仅 `subprocess.run(timeout=120s)`）；不能用于上传门禁（需要返回格式/尺寸/模式）。
- 结论：只保留现有 OCR 路径；不把 Tesseract 当作图片校验器。

### E. 系统级工具

- **ImageMagick**（本机 7.1.1，`convert`/`magick`）：可读格式/尺寸/旋转/灰度/缩放/栅格化 SVG；实测 `magick svg:figure.svg out.png` 成功（0.25s）。安全：必须用 argv 列表（无 shell）、禁 `@file`/policy.xml 限制、设 timeout/内存/线程上限、隔离临时目录；镜像未安装 ImageMagick（需加 apt 包，含 ghostscript 等依赖与 CVE 面）。
- **Inkscape**（本机 1.4）：SVG→PNG 成功（0.20s），但为大型桌面程序，镜像未安装，启动慢、依赖 X 库。
- **librsvg (`rsvg-convert`)**：本机未安装，但为最小 SVG 渲染器（无 JS，常用于服务器）；需 apt `librsvg2-bin`（+ libcairo/pango 已在镜像？需验证）。
- **LibreOffice soffice**：镜像已有 `libreoffice-writer`，但实测 `--convert-to png:draw_png_Export` 失败（`SfxBaseModel::impl_store ... Parameter 0x81a` / `no export filter`），Writer 组件无 PNG 导出；需安装 `libreoffice-draw`/`libreoffice-impress`（新增包）才可能，且 soffice 进程启动成本高、存在并发 profile 锁问题。
- 系统软件包 CVE/更新：apt 镜像随 Debian 基础镜像更新，需纳入 `pip-audit` 之外的镜像扫描（目前 CI 无镜像漏洞扫描）。
- 结论：M4 唯一可行路线在本运行镜像内是“新增渲染器系统包”（librsvg 推荐，ImageMagick 备选）；M5 可用 ImageMagick 子进程（但慢：0.2s/图，且需为服务端批量打分开销评估）。

### F. 其他考虑（未采纳）

- `cairosvg`（Python 包装 cairo/pango）：需系统 cairo/pango/ffi；PyPI 有 cairosvg 2.7.x（需核实维护与 CVE）；引入仍有 native 依赖；未在本次实测。
- `PyMuPDF`：可栅格化 PDF/SVG？偏 PDF；2.3 版本新增 onnxruntime 等重依赖；不推荐。
- `imageio`：依赖 Pillow（不可行）。
- `qrcode[png]`：`qrcode` 8.2/8.3 提供 `png` extra → `pypng`（纯 Python，无 native）；可移除 qrcode[pil] 对 Pillow 的传递依赖。

## 2. 12 维度打分（1=差，5=好；加权定性）

| 维度 | A OpenCV | B 签名/MIME | C 自研头解析 | D Tesseract 直读 | E 系统工具（librsvg/IM） |
|---|---|---|---|---|---|
| 1 功能覆盖率（M1–M6） | 3（无 SVG） | 1 | 3（无解码/SVG） | 1 | 3（M4/M5 可，M1 弱） |
| 2 安全维护状态 | 3 | 4（stdlib） /2（libmagic） | 4（小、可审） | 4 | 3 |
| 3 依赖体积 | 2（50–90MB） | 5 | 5 | 5 | 3（librsvg~几MB） |
| 4 原生代码攻击面 | 2（大） | 5/2 | 5 | 4（Leptonica） | 3 |
| 5 CVE 可见性 | 3（bundled libs） | 5 | 5 | 4 | 3（apt 需镜像扫描） |
| 6 安装部署复杂度 | 3 | 5 | 5 | 5 | 3（需改 Dockerfile） |
| 7 性能 | 4 | 5 | 5（0.02ms） | 3 | 2（0.2s 进程启动） |
| 8 OCR 效果 | 3 | 1 | 1 | 5（现状） | 4（预处理改善，见 05） |
| 9 格式兼容性 | 4 | 2 | 4（5 格式） | 4 | 4 |
| 10 可维护性 | 3 | 5/2 | 3（需持续维护规范） | 5 | 3 |
| 11 Docker 兼容性 | 4 | 5 | 5 | 5 | 2（镜像无包，需新增） |
| 12 长期维护成本 | 2 | 4 | 3 | 5 | 3 |

## 3. 推荐方案（组合，而非单一库）

1. **M1/M3（格式/尺寸/模式/预算）** → 纯 stdlib 受限头解析（POC `core.py`），按 C1 判定点一一映射；**保留 `Image.open().verify()` 的结构/CRC 强度**（PNG 加 CRC、GIF 帧遍历、JPEG 段遍历、EXIF 有界）并在迁移时对 JPEG 熵数据可选加一次受控解码（见未解决问题）。
2. **M2（完整性/解码）** → 首选：stdlib 头校验 + 对 JPEG/争议样本用受控外部解码（ImageMagick 或 OpenCV，带像素/超时预算）作为可选的“深校验”；若不做，则需负责人明确接受“不再做像素解码”的差异（Pillow `verify()` 本身也不解码像素，仅校验结构——这是重要事实）。
3. **M4（SVG→PNG）** → **推荐 `librsvg2-bin`（`rsvg-convert`）+ 现有 CJK 字体**（新增 Dockerfile apt 包）；备选 ImageMagick（需加 apt + policy）。**不可行**：现有镜像内无任何可用 SVG 渲染器（LibreOffice Writer 无导出过滤器；无 Inkscape/ImageMagick）。这是本次评估的**主要部署阻塞点**。
4. **M5（感知哈希）** → 首选接受现有降级（sha256-only，硬件零依赖）；若要保留 dHash，用 OpenCV（`cv2.imdecode`+`cvtColor`+`resize`）并加 5 MiB/16MP 预算；或 ImageMagick 子进程（慢）。
5. **M6（二维码）** → `qrcode[png]`（pypng 纯 Python）替换 `qrcode[pil]`；或前端生成。
6. **OCR** → 维持 Tesseract 直读（无需 Pillow）；如需低分辨率/倾斜样本预处理，用 ImageMagick 子进程（见 05 对照）。

## 4. 不推荐方案及原因

- **OpenCV 作为唯一替代**：不能解决 SVG 栅格化；新增最大原生攻击面；仍需头解析做像素上限；GIF 多帧/CMYK 行为需另测。
- **python-magic/libmagic 作为完整性校验**：MIME 不能发现截断/损坏，违反任务书；且镜像未装 libmagic。
- **Tesseract 当校验器**：无格式/尺寸/模式信息，资源不可控。
- **LibreOffice Writer 栅格化 SVG**：实测无 PNG 导出过滤器，失败。
- **`qrcode[pil]` 保留**：会使 Pillow 继续作为传递依赖存在，无法做到无 Pillow。

## 5. 依赖树对比

| 方案 | 新增运行依赖 | 移除的 Pillow 路径 | 传递依赖 | 镜像新增 apt 包 |
|---|---|---|---|---|
| 基线（现状） | — | — | pdfplumber→pillow, qrcode[pil]→pillow | 无 |
| 组合推荐（C + librsvg + qrcode[png] + 降级 M5） | 无 Python 新包（除 pypng 经 qrcode[png]） | 直接 `Pillow`；qrcode[pil]→pillow；**pdfplumber→pillow 仍在** | `pdfplumber 0.11.10 → pillow 13.0.0` **必须另行移除**（pdfplumber 的 `page.to_image()` 才用 Pillow；BidCraft 只用文本/表格提取，可考虑 `pdfplumber` 去掉 Pillow 依赖的版本/替代 `pdfminer.six` — 见未解决问题） | `librsvg2-bin`（约 1–2 MB + 已存在的 cairo/pango 可能需确认） |
| OpenCV | `opencv-python-headless 5.1.0.95` + numpy≥2 | 同上 | 同上 | 无 |
| ImageMagick | 无 Python | 同上 | 同上 | `imagemagick` (含 ghostscript 等) |

**关键发现**：即使移除 `Pillow` 直接依赖和 `qrcode[pil]`，`pdfplumber 0.11.10` 仍声明依赖 `pillow`（uv.lock 已证实）。因此“消除 Pillow 运行时依赖”必须同时处理 pdfplumber 的传递依赖（升级到不依赖 Pillow 的版本、或替换 PDF 文本提取后端、或用 `uv` 的 override——不推荐）。这是比“换图片库”更主要的迁移障碍。

## 6. 功能缺口与新增安全风险

| 项 | 缺口 | 风险 |
|---|---|---|
| 大格式支持 | POC 仅 5 种白名单格式；TIFF 尺寸读取（C2 现状可读）将退化为 (0,0) | 低（仅报告字段） |
| 像素级验证 | 头解析不解码像素；JPEG 熵数据未校验 | 低-中：与 Pillow `verify()` 强度接近（verify 也不解码像素），但需文档化 |
| GIF 多帧 | 头解析仅计帧数/透明，不解码帧 | 中：替换接口接受 GIF 但对帧内容无深检（现状 Pillow verify 亦不深检） |
| CMYK JPEG | 头解析识别 mode=CMYK；不做颜色转换 | 低（校验层） |
| EXIF | POC 读 Orientation；生产目前不用 Orientation | 无变化 |
| SVG 渲染 | 需新增系统渲染器；字体/布局与 Pillow 渲染存在视觉差异 | 中：DOCX/PDF 中示意图外观可能变化（文本换行/字体度量） |
| 感知哈希 | sha256-only 降级丢失 dHash 能力（现有降级逻辑已支持） | 低-中：查重召回率下降 |
| 新增系统包 | librsvg/ImageMagick 引入 apt 依赖，需镜像 CVE 扫描 | 中 |
| 子进程 | 外部工具需严格 argv/timeout/隔离 | 中；已有 POC 模式 |

## 7. 部署影响

- 必须修改 `Dockerfile`：新增 `librsvg2-bin`（若采用推荐 SVG 路径）；保留 `libreoffice-writer`、`tesseract-ocr*`、`poppler-utils`；无 ImageMagick/Inkscape。
- `uv sync` 结果：移除 Pillow（需同时处理 pdfplumber 传递依赖与 qrcode extra）→ 镜像体积减少（Pillow wheel ~5 MB 解压更大，含 libjpeg/libpng 等 bundled），但新增 librsvg 依赖。
- `docker-compose.yml` 资源限制不变。
- 无生产 API/DB 变更（校验结果字段保持 `format/mode/width/height/size/sha256`）。

## 8. 未解决问题（进入 04/07 进一步验证）

1. **pdfplumber → pillow 传递依赖**如何移除（升级/替换/裁剪）尚未确定——这是“零 Pillow”是否能真正达成的决定性项。
2. **SVG 渲染方案在最终镜像中是否可行**（librsvg 缺 C 库？字体一致性？）尚未在镜像内实测（本地只有 Inkscape/ImageMagick）。
3. **jpeg 完整性/解码强度**是否满足现有安全门禁的“真实可解码”语义（现状 `verify()` 也不解码像素，但需负责人确认）。
4. **感知哈希**是否必须保留 dHash（影响是否需要 OpenCV/ImageMagick）。
5. **ImageMagick / librsvg / OpenCV 的 CVE 现状**需在 Stage 7 复核（本次未安装 OpenCV，pip-audit 无法覆盖）。
