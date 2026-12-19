# 性能压测报告（v0.35.0 RC1，真实测量）

## 方法与环境

- 脚本：`scripts/v0350_anonymize_benchmark.py`（可重复执行；生成噪声图片的真实 DOCX，压缩率低，接近目标体积）
- 环境：Linux / Python 3.13.5 / SQLite 临时库；本机 **无 tesseract**，因此 OCR 回调为 None（图片登记 unchecked，符合真实部署缺 OCR 的行为）；时间均为 `time.perf_counter()`，内存为 `resource.getrusage().ru_maxrss`
- 运行：`.venv/bin/python scripts/v0350_anonymize_benchmark.py --sizes 10,30,50`

## 结果（2026-12-17，JSON 原样）

| 样本 | 文件大小 | 图片数 | 扫描耗时 | 脱敏耗时 | 交付质检耗时 | 峰值 RSS |
| --- | --- | --- | --- | --- | --- | --- |
| bench-10mb.docx | 10.61 MB | 9 | 0.022 s | 0.277 s | 0.134 s | 146.8 MB |
| bench-30mb.docx | 31.75 MB | 27 | 0.043 s | 0.810 s | 0.239 s | 242.5 MB |
| bench-50mb.docx | 54.07 MB | 46 | 0.068 s | 1.328 s | 0.391 s | 346.9 MB |
| 多图片（28.23MB，24 图） | 28.23 MB | 24 | 0.038 s | 0.716 s | 0.211 s | 346.9 MB |
| 并发 4 线程扫描（同一 28MB 样本） | — | — | 0.078 s 总耗时（单线程 0.066–0.076 s） | — | — | 346.9 MB |

- 所有样本：原文件 SHA256 不变（`source_sha_unchanged=true`），脱敏副本生成成功（`sanitized_created=true`）。
- 队列等待/失败率/重试次数：本机单进程队列，4 并发扫描全部成功、0 失败、0 重试（worker 崩溃恢复用例见 `test_anonymize_async` 的失败/取消路径）。

## 重要说明（不得夸大）

- 扫描/脱敏耗时**不含 OCR**：本机无 tesseract，图片走 unchecked 分支；真实 OCR 会增加每图数十~数百毫秒，需在部署环境（含 tesseract + 语言包）复测。
- 交付质检为 DOCX 规则解析（含图片关系/文本框/表格），PDF 多页/扫描件未做同类大体量压测。
- 50MB 样本略超上传上限（54.07MB）；实际 API 会以 413 拒绝 >50MB 文件，压测用于验证解析规模上限附近的表现。

## 结论

- 10–50MB 真实 DOCX 的扫描/脱敏/质检在秒级完成，峰值内存 <350MB；50MB 文件走异步入口，不会阻塞 HTTP 请求线程（见 ASYNC_JOB_VERIFICATION_REPORT）。
- 生产建议：`BIDCRAFT_MAX_CONCURRENT_JOBS` 默认 2；含 OCR 的批量图片文件应通过异步任务与独立 worker 处理。
