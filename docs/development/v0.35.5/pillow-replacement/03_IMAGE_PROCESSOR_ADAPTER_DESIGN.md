# 03_IMAGE_PROCESSOR_ADAPTER_DESIGN — 图片处理适配层设计

- 阶段：Stage 3（EVALUATION_ONLY；**不替换现有生产实现**）
- 设计产物：`poc/pillow_replacement/adapter.py`（设计骨架 + 参考实现，不入生产导入链）
- 设计目标：业务模块不再直接依赖 Pillow/OpenCV；所有图片能力经一个 Protocol 暴露；所有错误映射为稳定错误码。

## 1. 设计原则落地

| 原则 | 设计 |
|---|---|
| 1 业务只依赖接口 | `ImageProcessor(Protocol)`：`identify_format` / `inspect` / `validate` / `decode` / `normalize_for_ocr` |
| 2 具体实现放 adapter | `StdlibHeaderImageProcessor`（POC 参考实现）；未来 `PillowImageProcessor` / `OpenCVImageProcessor` 为独立 adapter |
| 3 不绕过上传验证 | `validate()` 返回 `ImageValidationResult`，调用方仍执行现有扩展名/大小/白名单判定（adapter 不改门禁，只提供原子能力） |
| 4 稳定错误码 | `AdapterError.CODES` 固定词表；`reason_code` 不携带库名/路径/内容 |
| 5 不泄露底层异常 | adapter 捕获并转 `AdapterError(code)`；`reason_code` 仅枚举 |
| 6 不依赖自动通道猜测 | `DecodedImage.channel_order` 显式字符串（`"RGBA"`/`"RGB"`/`"L"`），像素为 `bytes`，不共享可变缓冲 |
| 7 不隐式改 EXIF Orientation | `DecodedImage.pixels` 明确为“未应用 orientation 的原始方向”；方向在 `metadata.orientation` 显式给出，由调用方决定是否 `auto_orient`（`OCRImageOptions.auto_orient`） |
| 8 透明通道兼容差异需记录 | `ImageMetadata.has_alpha` 可为 `None`（不可靠时）；`OCRImage.color_mode` 记录实际输出（如 `L` 会把 alpha 展平——需在 05 记录） |
| 9 统一预算配置 | `ResourceBudget(frozen)`：`max_bytes=5 MiB`、`max_pixels=16_000_000`、`max_decode_seconds=5.0`、`max_concurrent=2`（与生产一致，不放松） |
| 10 可独立测试 | `tests/test_pillow_replacement_poc.py`（无 Pillow 环境亦 18/18 通过） |

## 2. 接口定义

```python
class ImageProcessor(Protocol):
    budget: ResourceBudget
    def identify_format(self, data: bytes) -> ImageFormat: ...
    def inspect(self, data: bytes) -> ImageMetadata: ...
    def validate(self, data: bytes) -> ImageValidationResult: ...
    def decode(self, data: bytes) -> DecodedImage: ...
    def normalize_for_ocr(self, image: DecodedImage, options: OCRImageOptions) -> OCRImage: ...
```

实现文件：`poc/pillow_replacement/adapter.py`（`ImageFormat`、`ImageMetadata`、`ImageValidationResult`、`DecodedImage`、`OCRImageOptions`、`OCRImage`、`ResourceBudget`、`AdapterError`、`StdlibHeaderImageProcessor`）。

## 3. 数据结构语义

### `ImageFormat`（Enum）
`PNG | JPEG | GIF | BMP | WEBP | UNKNOWN` — 与生产 `ALLOWED_REPLACEMENT_IMAGE_FORMATS` 对齐；`UNKNOWN` 永不被接受。

### `ImageMetadata`（frozen dataclass）
| 字段 | 类型 | 说明 / 未知时 |
|---|---|---|
| `format` | `ImageFormat` | 由 magic bytes + 结构解析决定 |
| `width`, `height` | int | 头解析所得 |
| `total_pixels` | int | `width*height`（不分配内存） |
| `frame_count` | `int \| None` | `None`=无法可靠读取（JPEG/PNG 记为 1；GIF 遍历块计数） |
| `has_alpha` | `bool \| None` | `None`=无法可靠判定（PNG color_type 4/6 → True；GIF 透明扩展 → True；BMP 32bit → True；JPEG → False） |
| `orientation` | `int \| None` | EXIF Orientation 1..8；`None`=缺失/无法解析 |
| `mode` | str | 映射到生产白名单：`1/L/LA/P/RGB/RGBA/CMYK/YCbCr` 或 `UNKNOWN` |
| `bit_depth`, `channels` | int | 头信息 |

### `ImageValidationResult`（frozen）
`accepted: bool`, `reason_code: str`, `format: ImageFormat`, `metadata: ImageMetadata | None`。
`reason_code` 词表（与生产判定点对齐）：`ok, too_large, too_many_pixels, bad_dimensions, unknown_format, unsupported_mode, bad_signature, truncated, crc_error, decode_failed, decode_unsupported, decode_timeout, decode_memory, invalid_argument, io_error, unsafe_input, empty`。

### `DecodedImage`（frozen）
- 像素格式：每通道 8-bit，`bytes`（不可变）；`width*height*len(channel_order)` 长度。
- 通道顺序：`channel_order` 显式（如 `"RGBA"`、`"RGB"`、`"L"`），**不得**依赖库默认 BGR 等隐式顺序。
- 所有权/生命周期：`bytes` 不可变副本，无隐式共享缓冲；dataclass frozen。
- 方向：**未应用 EXIF orientation**（与 Pillow `Image.open()` 默认行为一致，Pillow 需 `ImageOps.exif_transpose` 才旋转）。

### `OCRImageOptions` / `OCRImage`
`max_long_edge=4096, grayscale=True, auto_orient=True, min_side=0`；`OCRImage` 携带 `data/format/width/height/color_mode/orientation_applied/source_format` 用于与基线逐项差异记录。

## 4. 错误码映射（POC 参考实现）

`core.parse_image().reason` → `reason_code`：`bad_crc → crc_error`；`dimensions_overflow → too_many_pixels`；`executable_disguise → unsafe_input`；`truncated_chunk/segment/ext/frame → truncated`；`unknown_format → unknown_format`；`empty → empty`。
未知 reason → `decode_failed`（不发散）。

## 5. 与生产门禁的对应（C1 示例）

生产 `validate_replacement_image`（`anonymization.py:228-275`）判定顺序：
1. 扩展名白名单（业务层，留给调用方）
2. 空 / >5 MiB
3. 可执行伪装（前 16 字节 MZ/ELF/`#!`；前 512 字节 `<script`）
4. `Image.open().verify()`（结构/CRC 校验）
5. 读 format/mode/width/height；format ∈ 白名单；mode ∈ 白名单；width*height ≤ 16M

Adapter 提供 4/5 对应的 `validate()`；1/2/3 中 2/3 已在 POC `core.parse_image` 实现（`empty`/`too_large`/`executable_disguise`），迁移时调用方保持原扩展名判定。对应关系见 04 的 27 fixture 对照（26 一致、1 更严格）。

## 6. 未实现部分（明确范围）

- `decode()` 在 POC 参考实现中抛 `decode_unsupported`：真正的 Pillow-free 像素解码器不属于本次 POC（需 OpenCV/ImageMagick/自研）。
- `normalize_for_ocr()` 同理；OCR 对照用 `ocr_compare.ocr_with_preprocess`（ImageMagick 子进程）模拟替代路径。
- 并发预算 `max_concurrent` 仅定义，未实现信号量；迁移实现需在 adapter 构造/HTTP 层落实（生产 `deploy/docker-compose.yml` 已有 pids_limit/cpus/mem）。
- 4 个业务调用方（anonymization / documents.anonymize / images / similarity）**未改动**；生产代码未 import `poc.*`（AST 测试 `test_poc_package_not_imported_by_production` 锁定）。

## 7. 验收对照

- 业务解耦：Protocol + frozen 数据结构已定义并独立测试。
- 错误码统一：16 个稳定码，无底层异常文本。
- 无自动通道猜测、无隐式 EXIF 行为、透明通道差异显式记录。
- 资源预算单点：`ResourceBudget` 默认值与生产一致（5 MiB / 16M / 120s OCR 由调用方）。
- 适配器可独立测试：`tests/test_pillow_replacement_poc.py` 在有/无 Pillow 环境均通过。
