# 05_OCR_COMPATIBILITY_EVALUATION — OCR 与图片行为一致性测试

- 阶段：Stage 5（EVALUATION_ONLY）
- 语料标记：**SYNTHETIC_ONLY**（本次全部样本由 `poc/pillow_replacement/run_poc.py` 用 Pillow 合成，含 NotoSansCJK 中文文字；**未使用已授权真实客户语料**，不得宣称完成真实语料验证）
- 样本目录：`poc/pillow_replacement/fixtures/`；结果：`docs/development/v0.35.5/pillow-replacement/poc_results.json` 的 `ocr.samples`

## 1. 重要前提：生产 OCR 当前不使用 Pillow

`bidcraft/parsing/ocr.py::_ocr_image()` 直接执行：

```
tesseract <image> stdout -l chi_sim+eng --dpi 300
```

无 Pillow 解码/旋转/缩放/灰度前处理。因此“当前 Pillow 生产实现”对照组的实际行为 == `ocr_direct`（tesseract 读取原始文件）。候选组 `ocr_with_preprocess` 代表“若引入基于 ImageMagick 的无 Pillow 预处理（auto-orient + 灰度 + 最长边 4000 缩略）”。

对照组：`ocr_direct`（=当前生产）；候选组：`ocr_with_preprocess`（无 Pillow 替代预处理）。

## 2. 样本清单（10 类，Synthetic）

| 样本 | 类别 | 参考文本 |
|---|---|---|
| `ocr_zh.png` | 清晰中文印刷体 | 投标文件编制系统 / 项目名称：智慧园区建设项目 / 投标人：示例科技有限公司 |
| `ocr_lowres.png` | 低分辨率中文（12px） | 投标文件编制系统 / 报价表 总价 100 万元 |
| `ocr_tilt.png` | 倾斜扫描（旋转 8°） | 倾斜扫描件 资格预审 |
| `ocr_rotated.jpg` | 旋转（EXIF Orientation 6） | 旋转校正 评标报告 |
| `ocr_table.png` | 表格图片 | 序号/项目/金额/服务器/120万/存储/80万/交换机/35万 |
| `ocr_bg.png` | 复杂背景（色块+文字） | 准入条件 |
| `ocr_transparent.png` | 透明 PNG（RGBA 黑字透明底） | 透明背景 招标文件 |
| `ocr_cmyk.jpg` | CMYK JPEG | 中标候选人公示 |
| `ocr_multi.gif` | 多帧 GIF（单帧） | 扫描件 第一页 |
| `ocr_small.png` | 小字号招标文件（14px） | 第三章 评标办法 / 1. 资格审查标准 / 2. 技术评分明细表 |

## 3. 样本级结果（CER / WER / 周时）

| 样本 | 生产直读 CER | 生产直读 WER | 候选预处理 CER | 候选预处理 WER | 候选耗时(s) | 结论/差异 |
|---|---|---|---|---|---|---|
| ocr_zh.png | 0.0606 | 1.3333 | 0.0606 | 1.3333 | 0.275 | 相同；差异为半角冒号 `:` vs 全角 `：` |
| ocr_lowres.png | 0.0 | 0.0 | 0.0 | 0.0 | 0.230 | 相同且准确 |
| ocr_tilt.png | 1.0 | 1.0 | 1.0 | 1.0 | 0.209 | **两组均失败**（tesseract 无倾斜校正；8° 旋转未被纠正）→ 需 OSd/旋转检测，非本次替代引入 |
| ocr_rotated.jpg | 0.0 | 0.0 | 0.0 | 0.0 | 0.182 | 相同准确（tesseract 自行处理 EXIF 方向） |
| ocr_table.png | 0.125 | 0.3333 | 0.125 | 0.3333 | 0.236 | 相同；CER 来自换行/空格布局差异（见 spool 输出） |
| ocr_bg.png | 1.0 | 1.0 | **0.0** | **0.0** | 0.199 | **候选改善**：生产直读失败（复杂背景）；候选灰度+缩放后正确识别 |
| ocr_transparent.png | 0.0 | 0.0 | 0.0 | 0.0 | 0.187 | 相同准确（透明 PNG 直读可用；tf/PIL 无 alpha 展平问题） |
| ocr_cmyk.jpg | 0.0 | 0.0 | 0.0 | 0.0 | 0.207 | 相同准确 |
| ocr_multi.gif | 0.0 | 0.0 | **1.0** | **1.0** | 0.157（预处理跳过，不再计时） | **候选退化**：ImageMagick 预处理多帧 GIF 失败（输出空）→ 需 `magick ... [0]` 或跳过预处理 GIF |
| ocr_small.png | 0.9167 | 1.0 | 0.9167 | 1.0 | 0.200 | 两组均差（14px 中文过小；非颜色/替代引入） |

补充（原始 `poc_results.json` 的 `text` 字段）：
- `ocr_bg.png`：生产直读输出 `BARE`，候选输出 `准入条件`。
- `ocr_table.png`：两组输出均为 `序号 项目 金额\n1 服务器...`，CER 来自空格外字符/顺序，列结构基本一致。
- `ocr_multi.gif`：生产直读 `扫描件 第一页`，候选预处理 `""`。

## 4. 汇总指标

| 指标 | 生产直读 | 候选预处理 |
|---|---|---|
| 平均 CER（10 样本） | 0.4102 | 0.4102（bg 改善 -1.0，gif 退化 +1.0，抵消） |
| 中位 CER | 0.0606 | 0.0606 |
| 准确（CER<0.2）样本数 | 5/10 | 5/10 |
| 失败样本（CER≥0.9） | ocr_tilt, ocr_small, ocr_bg | ocr_tilt, ocr_small, ocr_multi.gif |
| 平均处理耗时（tesseract 单次含/不含预处理） | 0.172–0.246s | 0.157–0.275s |
| 解码失败率 | 0/10（tesseract 全部返回文本） | 0/10（1 个空文本） |

> 注意：`poc_results.json` 中 `ocr.samples[].direct` 不含 seconds（仅 candidate 记时）；直读 vs 预处理总时延对比未严格同测，故耗时列为定性。

## 5. 必须记录的兼容性差异

| 项 | 生产（Pillow-free 直读） | 候选（ImageMagick 预处理） | 影响 |
|---|---|---|---|
| 图片方向 | tesseract 自行处理 EXIF（`ocr_rotated.jpg` 正确） | `-auto-orient` 后一致 | 无差异 |
| 透明 PNG | 直读正确 | 正确 | 无 |
| CMYK JPEG | 直读正确 | 正确 | 无 |
| 多帧 GIF | 正确（首帧） | **失败（空文本）** | **P1**：候选预处理必须显式取首帧或跳过 GIF |
| 复杂背景 | 失败 | 改善 | 正向 |
| 倾斜 | 均失败 | 均失败 | 既有缺口，非替代引入 |
| 小字号 | 均差 | 均差 | 既有缺口 |
| 表格结构 | 两组输出一致（空格外差异） | 同 | 低 |
| 图片尺寸变化 | 无（原始） | 最长边≤4000，可能缩小 | 需在迁移时记录（本样本均<4000 未触发） |
| 灰度转换差异 | 无 | 灰度 | 本样本未见关键字段丢失 |

## 6. 验收判定

- 关键字段静默丢失：**候选预处理在 `ocr_multi.gif` 上出现空文本（退化）**；其余样本无关键字段丢失。
- 新错误旋转：无（rotated.jpg 两组均正确）。
- 透明/颜色模式丢字：无（transparent/cmyk 均正确）。
- 不可兼容格式处理：GIF 需在迁移实现中明确“跳过预处理”或取 `[0]` 帧；倾斜/小字为既有能力缺口。

**结论：在 SYNTHETIC 语料上，候选预处理相对生产直读无整体提升（平均 CER 持平），引入一处 GIF 退化且修复简单；OCR 路径本身不需要 Pillow（生产已是 tesseract 直读）。真实客户语料验证 MISSING（SYNTHETIC_ONLY）。**

## 7. 缺口与后续

1. 真实授权语料（中文招标文件扫描件/表格）未测 → 必须标记缺口，不得下“OCR 质量不下降”的强结论。
2. 倾斜校正（OSD）、14px 小字增字是既有缺口，非本次替代范围。
3. 若迁移阶段采用 ImageMagick 预处理，需补齐：多帧 GIF 处理、透明 PNG `-background white -alpha remove` 明确定义、>4000px 缩放差异的样本级复测。
4. 生产当前无预处理 → 替代方案可**保持零预处理**（完全不经 Pillow），此时 OCR 行为与现状逐字节一致，无兼容风险；是否引入预处理是独立决策。
