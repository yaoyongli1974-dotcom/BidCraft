# 01_PILLOW_USAGE_INVENTORY — Pillow 使用面完整盘点

- 阶段：Stage 1（EVALUATION_ONLY）
- 基线：`b32caa3349c5fbc01938a3b3ea48eab210f907f9`（v0.35.4）
- 方法：`grep -rn "PIL\|Pillow" bidcraft/ tests/ scripts/` + AST 扫描（`scripts/security/verify_no_pillow_runtime.py::scan_production_imports`）+ 逐文件阅读调用路径；确认无 `importlib.import_module("PIL")` 或 `__import__("PIL")` 动态导入（AST 字符串常量扫描无额外命中）。

## 1. 能力矩阵（逐项核实）

| 能力 | 生产是否使用 Pillow | 实际行为 |
|---|---|---|
| 文件识别 | 部分 | `images.image_kind()` 纯 magic bytes（PNG/JPEG）；`validate_replacement_image` 用 Pillow 真实 format 与扩展名交叉验证；未见 MIME 使用 |
| 尺寸读取 | 是 | `validate_replacement_image`（Pillow `image.width/height`）、`documents/anonymize.py::_image_size`（Pillow，失败 `(0,0)`） |
| 格式识别 | 是 | PNG/JPEG/GIF/BMP/WEBP（`ALLOWED_REPLACEMENT_IMAGE_FORMATS`），TIFF 被拒 |
| 图片解码 | 是 | 仅 `Image.open(...).verify()`（替换接口）；未做完整像素解码，无 `load()` 后的像素运算 |
| 模式处理 | 是 | 读 `image.mode` 并对照白名单 `{1,L,LA,P,RGB,RGBA,CMYK,YCbCr}`；无模式转换调用（除 similarity 的 `convert("L")`） |
| 方向处理 | 否 | 生产无 EXIF Orientation 读取/应用 |
| 旋转 | 否 | 生产无旋转 |
| 缩放 | 是（仅 similarity） | `similarity/image.py` `resize((hash_size+1, hash_size))`；无最大边长逻辑 |
| 灰度化 | 是（仅 similarity） | `similarity/image.py` `convert("L")` |
| OCR | 否 | `parsing/ocr.py` 直接 `tesseract <file> stdout -l chi_sim+eng --dpi 300`，无 Pillow 前处理 |
| 临时文件 | 是（间接） | `anonymization.py` `_ocr_runner` 写临时文件供 tesseract；与 Pillow 无关；`svg_to_png_bytes` 内存缓冲 |
| 异常处理 | 是 | 替换接口捕获任意异常→400/500；`_image_size` 捕获→(0,0)；similarity 捕获→"" |
| 安全限制 | 是 | 见 00 基线第 9 节：5 MiB / 16MP / 格式与模式白名单 / 可执行伪装拒绝 / SVG 白名单 |

## 2. 生产调用点清单（5 个文件、5 个功能点）

### C1 `bidcraft/anonymization.py:243` — `validate_replacement_image()`
- 调用位置：`bidcraft/anonymization.py:243-275`；上游调用 `replace_image()`（约 644 行）、API `POST /projects/{ref}/anonymization/{job_id}/images/replace`（`bidcraft/api/routes/anonymization.py` 约 390 行，流式读取 ≤5MB）。
- 输入来源：HTTP multipart 上传（不可信）。
- 输出：dict `{format, mode, width, height, size, sha256}`；失败抛 `AnonymizationError(400/413/500)`。
- 目的：替换图片安全门禁（扩展名/大小/可执行伪装/真实格式/模式/像素数）。
- 是否主进程：是。
- 资源限制：字节 5 MiB、像素 16M、格式/模式白名单。
- 可替代性：**可**（纯 header 校验即可镜像全部判定点；POC `core.validate_image` 已验证 27 个 fixture 中 26 个一致，1 个更严格）。
- 备注：`Image.open().verify()` 不解码像素；POC 纯 stdlib PNG chunk+CRC 校验比 Pillow verify 更严格（`bad_crc.png` Pillow 接受、POC 拒绝）。

### C2 `bidcraft/documents/anonymize.py:977` — `_image_size()`
- 调用位置：`_image_size(data)` 由 `_scan_images()`（1053 行，DOCX 脱敏扫描）调用。
- 输入来源：上传 DOCX 的 `word/media/*`（不可信）。
- 输出：`(width, height)`；无法解析 → `(0, 0)`（不阻断扫描）。
- 目的：脱敏报告中记录图片尺寸。
- 是否主进程：是。
- 资源限制：无独立字节限制；用 `BytesIO` 打开，仅读头。
- 可替代性：**可**（`core.parse_image` 读头即得宽高；保持 `(0,0)` 回退语义）。注意 `_IMAGE_SUFFIXES` 含 `.tiff/.tif/.emf/.wmf/.svg`，现状 Pillow 对 TIFF 可读尺寸、对 EMF/WMF/SVG 失败返回 0；POC header parser 只支持白名单 5 种，TIFF 将返回 0（兼容差异，见 02/04）。

### C3 `bidcraft/images.py:31,488` — `svg_to_png_bytes()` / `url_resolver()`
- 调用位置：顶层 `from PIL import Image, ImageDraw, ImageFont`（31 行）；`svg_to_png_bytes()` 488-584 行；`url_resolver` 606 行（DOCX/PDF 渲染时把 `.svg` 文件栅格化为 `.docx.png`）；生成链 `bidcraft/images.py:1237-1246`（LLM 或本地示意图 SVG）。
- 输入来源：`sanitize_svg()` 白名单后的 SVG 子集（rect/line/circle/ellipse/polygon/text + `#hex`/命名色；禁 script/外部引用/DOCTYPE/CDATA），最大 200 KiB。
- 输出：PNG bytes（800×450 默认，宽高 clamp ≤4000）。
- 目的：DOCX/PDF 不能直接嵌入 SVG，需位图。
- 是否主进程：是。
- 资源限制：SVG 大小 200 KiB；画布 ≤4000×4000；字体本地文件。
- 可替代性：**有条件**。POC 用系统工具栅格化成功（本机 Inkscape 0.20s、ImageMagick 0.25s、Pillow 0.027s）；**但生产 Docker 镜像仅装 `libreoffice-writer`，不含 Inkscape/ImageMagick/rsvg，且 Writer 无 PNG 导出过滤器**（实测 `soffice --convert-to png:draw_png_Export` 失败 `no export filter`）。替代需新增镜像系统包（如 `librsvg2-bin` / `inkscape` / `imagemagick`）或引入 Python 渲染库（如 cairosvg → 需 cairo/pango）——属于部署变更，需负责人决策。

### C4 `bidcraft/similarity/image.py:36,73` — `calculate_perceptual_hash()`
- 调用位置：`perceptual_available()` 36 行；`calculate_perceptual_hash()` 73 行；被 `similarity/image.py:169` (`"phash": calculate_perceptual_hash(data)`) 与 293/307 行 `perceptual_available` 使用。
- 输入来源：项目图片字节（不可信）。
- 输出：16 位 hex 字符串；失败/无 Pillow → `""`；结果带 `perceptual_available` 标志。
- 目的：图片查重（dHash 8×8）。
- 是否主进程：是。
- 资源限制：**无显式像素/字节上限**（`Image.open` 后直接 `convert("L").resize(...)`）——现状缺口，替代实现应加预算。
- 可替代性：**可降级**（现存 `sha256`-only 路径即无 Pillow 行为，功能降级为精确哈希）；若要保留 dHash 需替代解码/灰度/缩放（OpenCV 或 ImageMagick）。

### C5 `bidcraft/api/routes/billing.py:152-158` — `order_qr()`
- 调用位置：`order_qr()` 146-160 行；`import qrcode`（可选 extra `api`），`qrcode.make(code_url)` → `image.save(buffer, format="PNG")`。
- 输入来源：服务端生成 `code_url`（非不可信）。
- 输出：PNG bytes；缺 qrcode → 503。
- 目的：账单支付二维码。
- 是否主进程：是。
- 资源限制：无（URL 长度由服务端控制）。
- 可替代性：**可**：`qrcode` 可选依赖 `[pil]` 是 Pillow 的传递路径；可用 `qrcode` 的 `[png]` extra（`pypng`，纯 Python）产出 PNG，或用其他二维码库/前端生成；需修改 `pyproject.toml` 的 `qrcode[pil]` → `qrcode[png]`（**本次未改**，属正式迁移授权范围）。

## 3. 测试与脚本调用点

| 文件 | 用途 | 是否生产 |
|---|---|---|
| `tests/test_pillow_cve_2026_137940.py` | CVE 可达性/AST/子进程 SIGFPE/拒绝 TIFF 与 mode I | 否（测试） |
| `tests/test_similarity_image.py` | PIL `importorskip`，生成 dHash fixture | 否 |
| `tests/test_anonymize_images.py` | PIL 生成替换图片 | 否 |
| `tests/test_anonymization_security.py` | PIL 生成 PNG fixture | 否 |
| `tests/test_document_anonymize.py` | PIL 生成 DOCX 内嵌 PNG（缺 PIL skip） | 否 |
| `tests/test_v0353_docx_security.py` | PIL 生成 9000×9000 超大 PNG | 否 |
| `scripts/v0353_ocr_real_accuracy.py` 等 5 个 | OCR/脱敏基准脚本，`ImageFont` 生成样本 | 否（工具） |

测试文件均为“测试辅助生成 fixture”，不构成生产调用链；若生产移除 Pillow，这些测试需替换 fixture 生成器（属正式迁移工作量）。

## 4. 动态/间接调用核实

- 未发现 `importlib.import_module`、`__import__`、`eval` 等对 `PIL` 的动态引用。
- `bidcraft/images.py` 顶层 `from PIL import ...` 使**任何** import `bidcraft.images` 的模块（`cli.py`、`workers/__init__.py`、`similarity/image.py`、`mcp.py`）在无 Pillow 环境直接 `ModuleNotFoundError`（已在无 Pillow venv 实测）。这与 `similarity/image.py` 自身“Pillow 可选”的注释矛盾——`bidcraft.images` 实际是硬依赖。
- `qrcode[pil]` 与 `pdfplumber` 为传递依赖（`uv.lock` 已确认）。

## 5. 可替代性结论（一一映射）

| 调用点 | 最小能力单元 | 推荐替代 | 备注 |
|---|---|---|---|
| C1 替换图片校验 | 格式识别 + 尺寸 + 模式 + 完整性 | 纯 stdlib 受限头解析（POC `core`）或 OpenCV 解码校验 | POC 在 27 fixture 上与生产 26 一致、1 更严格；对“真正解码失败但头合法”的文件，头解析比 `verify()` 弱（不读 IDAT 内容）——需补像素级检查（见 04） |
| C2 DOCX 图片尺寸 | 尺寸读取 | `core.parse_image`（白名单 5 格式） | TIFF 现可读尺寸，替代后返回 0（兼容差异） |
| C3 SVG 栅格化 | SVG 子集→PNG（含 CJK 字体） | 需系统渲染器（librsvg/Inkscape/ImageMagick）或 cairosvg | **当前 Docker 无可用渲染器**；运行时影响均需评估 |
| C4 感知哈希 | 解码 + 灰度 + 缩放 | OpenCV（cv2.cvtColor/resize）或 ImageMagick 子进程；或接受 sha256-only 降级 | 现状无像素预算；替代应加 |
| C5 二维码 | PNG 编码 | `qrcode[png]`（pypng）或前端生成 | 需改 extra 声明 |

## 6. 盘点验收

- 生产调用点：5 个（C1–C5），全部列明文件/行/函数/输入/输出/资源限制/可替代性。
- 测试调用点：6 个测试文件 + 5 个脚本，全部列明。
- 动态导入核对：无。
- 无“图片处理统一由 OpenCV 替代”式泛化结论；每个点独立给出映射。
