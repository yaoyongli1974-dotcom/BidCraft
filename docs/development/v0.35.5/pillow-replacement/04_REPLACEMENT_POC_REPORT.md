# 04_REPLACEMENT_POC_REPORT — 替代实现 POC 报告

- 阶段：Stage 4（EVALUATION_ONLY）
- POC 位置：`poc/pillow_replacement/`（**未被任何生产模块导入**，AST 测试锁定）
- 运行方式：`.venv/bin/python poc/pillow_replacement/run_poc.py`（Pillow 仅用于合成 fixture；被测校验路径纯 stdlib）
- 实测结果：`docs/development/v0.35.5/pillow-replacement/poc_results.json`
- 单元/集成测试：`tests/test_pillow_replacement_poc.py`（18 项，有 Pillow 与无 Pillow venv 均通过）

## 1. POC 构件

| 文件 | 说明 |
|---|---|
| `core.py` | 纯 stdlib 受限头解析器（PNG/JPEG/GIF/BMP/WEBP）：`detect_format`、`parse_image`、`validate_image`；字节/像素/块数上限；无像素分配 |
| `adapter.py` | Stage 3 适配层骨架 + `StdlibHeaderImageProcessor` 参考实现 |
| `svg_raster.py` | SVG→PNG：按 `rsvg-convert` → `inkscape` → ImageMagick 顺序尝试；argv 列表、无 shell、隔离 HOME/TMPDIR、30s 超时、输出 ≤16MB、拒绝 script/外部引用 |
| `ocr_compare.py` | `ocr_direct`（生产等价：tesseract 直读原文件）与 `ocr_with_preprocess`（ImageMagick `-auto-orient -colorspace Gray -resize 4000x4000> -strip`） |
| `run_poc.py` | 生成 30 个 fixture，对比生产 `validate_replacement_image` 与 POC `validate_image`，输出 OCR/ SVG/时延 JSON |

## 2. 格式覆盖与输入异常（30 个 fixture）

**结论：29/30 与生产门禁判定一致；唯一不一致 `bad_crc.png` 为 POC 更严格（POC 拒绝，Pillow `verify()` 接受）。**

| fixture | 生产 Pillow 门禁 | POC | 说明 |
|---|---|---|---|
| ok.png / ok.jpg / bmp.bmp / webp.webp | 接受 | 接受 | 5 格式正常 |
| transparent.png (RGBA) | 接受 | 接受 | has_alpha=True |
| cmyk.jpg | 接受 | 接受 | mode=CMYK |
| rotated.jpg (EXIF 6) | 接受 | 接受 | POC 读出 orientation=6（生产不读） |
| bad_exif.jpg（IFD 偏移越界） | 接受 | 接受 | POC 返回 orientation=None（容错） |
| multi.gif（3 帧） | 接受 | 接受 | POC frame_count=3 |
| ocr_*.png/jpg/gif | 接受 | 接受 | 文字样本 |
| truncated.png | 拒绝 | 拒绝 (`truncated_chunk`) | |
| bad_header.png | 拒绝 | 拒绝 (`truncated`) | |
| png_header_only.png | 拒绝 | 拒绝 (`truncated`) | |
| empty.bin / text.txt | 拒绝 | 拒绝 (`empty`/`unknown_format`) | |
| exe.png / html.png | 拒绝 | 拒绝 (`executable_disguise`) | |
| huge.png (6000×3000=18MP) | 拒绝 | 拒绝 (`too_many_pixels`) | |
| huge_header.png (声明 20000×20000) | 拒绝 | 拒绝 (`too_many_pixels`) | 无内存分配 |
| mode_i.tif（TIFF） | 拒绝 | 拒绝 (`unknown_format`) | 后缀伪造同样拒绝 |
| **bad_crc.png** | **接受** | **拒绝 (`bad_crc`)** | POC 校验 PNG chunk CRC，比 Pillow verify 更严格 |

未覆盖的类别：GIF 动画帧内容（仅计帧数）、CMYK 颜色正确性、不支持模式的更多模式（如 F/I 已由 TIFF 覆盖、PNG 16-bit 灰度未建 fixture）、WebP 透明/动画——列入剩余缺口。

## 3. 安全验证

| 项 | 结果 | 证据 |
|---|---|---|
| 解码超时 | 头解析无解码；SVG/OCR 外部进程带 timeout（30s/120s） | `svg_raster.TIMEOUT_S=30`、`ocr_compare.OCR_TIMEOUT_S=120` |
| 子进程异常退出 | `rasterizer_failed` / `tesseract_failed` 稳定码 | `svg_raster.py`、`ocr_compare.py` |
| 子进程持续占用 CPU | `subprocess.run(timeout=...)` 强制超时 → `rasterizer_timeout`/`timeout` | 代码 + 测试 `test_svg_raster_rejects_unsafe_without_subprocess` |
| 内存预算超限 | 头解析仅读头；无 `width*height` 分配；`too_many_pixels` 在任何解码前拒绝 | `core.max_pixels` 检查先于任何像素读取 |
| 临时文件清理 | 全部用 `tempfile.TemporaryDirectory()` 上下文 | `svg_raster.py`、`ocr_compare.py` |
| 并发请求资源上限 | 预留 `ResourceBudget.max_concurrent=2`；未实现信号量（缺口） | `adapter.py` |
| 路径穿越 | 不按文件名读写；临时目录内固定文件名 | `svg_raster.py`（`figure.svg`/`figure-*.png`） |
| 符号链接 | 仅写新临时目录，不跟随输入路径 | 同上 |
| 异常日志脱敏 | `SvgRasterError`/`OcrError` 只带稳定码，不附 stderr/路径/内容 | 代码 |
| 解码器 DoS | 二进制解析线性时长：30 fixture 平均 0.021 ms 最大；100KB 垃圾 PNG 头 <1s 拒绝（测试） | `poc_results.json.timings_ms` |
| 不安全 SVG | 含 `script`/`onload` 在任何子进程前拒绝 `unsafe_svg` | `test_svg_raster_rejects_unsafe_without_subprocess` |

## 4. 资源限制对照表

| 预算 | 生产现状 | POC 候选 | 判定 |
|---|---|---|---|
| 最大上传文件大小 | 5 MiB（替换）/ 10 MiB（通用上传） | `core.MAX_BYTES = 5 MiB` | 未增加（一致） |
| 最大图片像素 | 16,000,000 | `core.MAX_PIXELS = 16,000,000` | 未增加（一致） |
| 最大解码时间 | 无显式（Pillow 同步调用）；OCR 120s | 头解析 <0.1 ms；SVG 30s；OCR 120s | 未增加 |
| 最大并发 | compose cpus=2 / pids 256 / mem 4g | `max_concurrent=2`（未落实） | **BLOCKED（未实现信号量）** |
| 最大内存预算 | compose mem 4g | 头解析 O(1)；外部进程需单独 cgroup/rlimit 未验证 | 部分未证 |

## 5. 各能力候选可行性判定

| 能力 | 候选 | 判定 | 说明 |
|---|---|---|---|
| M1 格式/尺寸/模式 | stdlib 头解析 | **可行** | 29/30 一致 + 1 更严格 |
| M2 完整性 | PNG CRC 已校验；JPEG 仅结构；无像素解码 | **部分可行** | 与 Pillow `verify()` 强度相近（verify 也不解码像素），需负责人确认可接受 |
| M3 像素预算 | 头解析先于解码拒绝 | **可行** | |
| M4 SVG→PNG | 本机 Inkscape 0.226s / ImageMagick 0.246s / Pillow 0.026s | **BLOCKED（生产镜像）** | 生产 Docker 仅 `libreoffice-writer`，测试 `soffice --convert-to png:draw_png_Export` 报 `no export filter`/`SfxBaseModel::impl_store ... Parameter 0x81a`；镜像无 Inkscape/ImageMagick/rsvg-convert。需新增 apt 包（如 `librsvg2-bin`）方可 |
| M5 dHash | 无 Pillow 时仅 sha256 降级（现有行为）；dHash 需解码器 | **部分可行** | 降级可行；保留 dHash 需 OpenCV/ImageMagick |
| M6 二维码 | `qrcode[png]`（pypng） | **可行（需改 extra）** | 未在本次修改 pyproject |

## 6. 与生产调用链的隔离

- 生产代码未改动；`poc/` 不在 `bidcraft` 包内；`test_poc_package_not_imported_by_production` 用 AST 断言 `bidcraft/**/*.py` 无 `poc` import。
- 无环境变量默认切换；POC 仅脚本/测试显式导入。

## 7. 未通过/未验证项（BLOCKED 记录）

1. **SVG 栅格化在当前生产镜像内不可用**（无 SVG 渲染器；LibreOffice Writer 无 PNG 导出）——需负责人决定是否允许新增系统包；新增系统包后的镜像内实测尚未完成（本次 Docker 构建因 apt 网络超时未完成，见 06）。
2. **并发信号量/内存 rlimit** 未在 POC 落实和实测。
3. **JPEG 熵数据完整性** 未做解码级校验。
4. **GIF 多帧内容 / WebP 动画 / PNG 16-bit / 非白名单模式的系统覆盖** 不完整。

## 8. 结论

- 头解析/校验替代（C1、C2、adapter 校验契约）在 30 个 fixture 上达到与生产门禁同等或更严格的效果，性能 0.02ms/文件、无内存分配。
- 但“完整移除 Pillow 运行时依赖”在本 POC 内**未达成**：SVG 栅格化在目标镜像中**不可用（BLOCKED）**，感知哈希需额外解码器或接受降级，PDF 解析链的 `pdfplumber→pillow` 传递依赖未处理。
- 因此 POC 判定：**REPLACEMENT_FEASIBLE_WITH_LIMITATIONS 的前提未全部满足**，最终结论见 08（当前证据下倾向 `REPLACEMENT_BLOCKED`，原因：SVG 渲染与 pdfplumber 传递依赖两处硬阻塞 + 并发/内存预算未证）。
