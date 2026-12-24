# BidCraft PDF 处理调用链安全审查报告（pypdf CVE-2026-150312 专项）

## 1. 审查范围与方法

- 基线：`main` = `3eb272035b4fedaaaa7cf4a290cb9b06f0331c10`
- 审查方式：全仓库检索 `pypdf` / `PdfReader` / `PdfWriter` / `PdfMerger` / `pdfplumber` / `load_document` / PDF 上传入口，结合源码逐项核对与本地测试验证。
- 本报告只记录真实代码路径；不凭 CVE 名称推断代码调用，不将未执行的验证写为通过。

## 2. PDF 处理调用链清单

| # | 文件位置 / 函数 | 入口 | 输入 | pypdf API | 异常处理 | 资源控制 | 风险与整改 |
|---|---|---|---|---|---|---|---|
| 1 | `bidcraft/parsing/loader.py::_extract_pdf_core` | 由 `_read_pdf` 的隔离子进程 worker 调用 | 本地暂存/已落盘 PDF 文件（用户上传或本地数据） | `PdfReader(str(path))`、`reader.pages`、`page.extract_text()` | worker 内捕获异常记录 `meta["pdf_error"]`；worker 崩溃/超时由父进程 `PdfParseError`/`PdfParseTimeout` 安全失败 | `_guard_pdf_input`：非空、`≤ max_pdf_upload_bytes`（默认 50MB）、前 1024 字节必须含 `%PDF-`；`pdf_max_pages` 默认 2000；`pdf_parse_timeout` 默认 30s；子进程隔离 | **主风险 CVE-2026-150312 路径**：7.1.0 解析恶意 CMap 可致内存耗尽。已升级 `pypdf==7.2.0` 修复；同时增加输入/页数/超时/子进程边界 |
| 2 | `bidcraft/parsing/loader.py::_extract_pdf_core`（pdfplumber fallback） | pypdf 未提取到文本时 fallback | 同上 | 无 pypdf API；`pdfplumber.open(..., pages=1..limit+1)`、`pdf.pages`、`extract_text`、`extract_tables` | 同上，异常记录 `pdf_error` | 使用 `pdf_max_pages` 限制；仅在隔离 worker 内、受 `pdf_parse_timeout` 约束 | 防止无限页遍历/异常 PDF 拖垮服务；超时由父进程终止子进程 |
| 3 | `bidcraft/parsing/loader.py::_read_pdf` | `load_document` 的 `.pdf` 分支 | 同上 | 通过 `_run_pdf_worker` 调用；自身不直接持有 pypdf | `PdfParseTimeout`/`PdfParseError` 向上抛，由调用方安全失败；解析错误写入 `meta["pdf_error"]` 并进入受控 OCR/needs_ocr 流程 | 继承 #1；OCR 由 `ocr.py` 独立子进程+`ocr_timeout`/`ocr_max_pages`；MinerU 失败回退且不阻塞 | 之前 pypdf 解析在请求/worker 主进程内同步执行；现隔离到带超时子进程 |
| 4 | `bidcraft/parsing/loader.py::load_document` | 所有文档解析统一入口 | 文件路径 | 仅 `.pdf` 经 `_read_pdf` 进入 | 非 PDF / 伪造 / 空 / 超限由 `PdfParseError` / `OversizedUploadError`（均 `ValueError` 子类）拒绝 | 同上 | 消除“仅按扩展名分派、不检查 PDF 文件头/大小/空文件”的缺口 |
| 5 | `bidcraft/pipeline.py::parse_documents` / `parse_project` | 招标文件上传解析 `POST /projects/{ref}/sources`、重解析 `POST /projects/{ref}/parse` | 用户上传的招标 PDF（API 侧 `MAX_TENDER_UPLOAD_BYTES=50MB`、`TENDER_UPLOAD_SUFFIXES` 白名单；`_project` + `_require_write` 权限） | 经 `load_document` → `_read_pdf` | 单文件解析异常写入 `parse_state=failed` 与 `parse_note`，其他来源继续；无文本时整体 `ValueError` → HTTP 400；上传失败 `_discard_source` 清理 | API 50MB 流式截断；`_apply_parse_limits` 字符/页/表上限；loader 的 PDF 大小/页数/超时限制 | 上传 PDF 仍同步等待解析，但被 30s 子进程超时与页数上限界定；失败不留下孤儿源文件（测试覆盖） |
| 6 | `bidcraft/api/routes/projects.py::upload` / `reparse` | HTTP 招标上传 / 重解析 | 用户上传或项目已存 PDF | 间接通过 pipeline | 捕获 `ValueError` → 400；其他异常走统一错误处理，不向用户泄露内部路径/堆栈 | 权限 `_project`/`_require_write`；项目目录隔离；`source_file` 下载检查 `sources` 根目录 | 跨租户访问由项目授权校验与路径根检查隔离（新增回归测试） |
| 7 | `bidcraft/user_docs.py::save_upload` + `bidcraft/workers/knowledge.py::_run_kb_reindex_job` + `bidcraft/knowledge.py::index_local` | 个人知识库文档上传 `POST /my/docs`（202 + `kb_reindex` 后台 Job） | 用户上传 PDF（`MAX_USER_DOC_BYTES=50MB`、`validate_declared_type` magic 校验） | 后台 Job 中经 `load_document` → `_read_pdf` → 隔离解析 | 后台 Job 失败记录 Job 状态；`index_local` 单文件异常 debug 跳过，不中断整库；文件哈希校验 | `_iter_files` 限制 `MAX_FILES=500`、`MAX_FILE_BYTES=25MB`；Job 队列/租约/fencing；PDF loader 限制 | 后台任务不阻塞 Web 请求；损坏/超时 PDF 不会使 worker 进程异常退出（隔离 subprocess + 异常捕获） |
| 8 | `bidcraft/certificate_ocr.py::recognize_certificate` → `_extract_text` | `POST /my/certificates/recognize` | 用户上传证书 PDF（`EVIDENCE_SUFFIXES`，≤10MB，`billing_user` 鉴权） | 经 `load_document` → `_read_pdf` | 解析异常向上抛出由路由转为错误；OCR 失败写入 warnings，不伪装识别成功 | `TemporaryDirectory(prefix="bidcraft-cert-")` 自动清理临时文件；大小/后缀校验；PDF loader 边界 | 临时文件隔离与自动清理；无跨用户路径拼接 |
| 9 | `bidcraft/calibrate.py::_calibrate_file` / `bidcraft/evaluation/tender_quality.py::evaluate_tender_file` | 本地校准/质量评估工具/脚本 | 本地数据集 PDF | 经 `load_document` → `_read_pdf` | `_calibrate_file` 单文件异常记录 error 继续；`test_bad_pdf` 验证损坏 PDF 记录 error 且 needs_ocr | PDF loader 大小/页数/超时边界 | 本地批处理中单文件资源受限，单文件失败可继续（批量资源控制测试覆盖） |
| 10 | `bidcraft/evaluation/delivery_quality.py::_PdfDocument` / `build_delivery_report` | `POST /projects/{ref}/delivery-quality/checks`（upload/from_export/source_file）及 `delivery_qa` 异步 worker | 用户上传/项目交付 PDF（路由 `MAX_ARTIFACT_BYTES=50MB`、`detect_format` 扩展名+magic；权限写检查） | **不直接调用 pypdf**；使用 `pdfplumber.open` 读取文本/页码/对象 | `_PdfDocument` 初始化失败先关闭资源；`build_delivery_report` 把异常统一转为 `DeliveryQaError(422)`，响应仅保留异常类型，不泄露原始路径/堆栈（服务端 logger 记录） | 新增 `_guard_pdf_input`（非空、≤50MB、`%PDF-` 文件头）；`pdf_max_pages` 页数上限（`limit+1` 探测，超限 422）；异步 Job 租约/fencing | 修复初始化泄漏与 PDF 页数/输入边界；`pdfplumber` 仍为进程内解析（残余风险见第 5 节） |
| 11 | `bidcraft/parsing/mineru.py::parse_pdf` | `_read_pdf` 在启用 MinerU 时优先尝试 | 用户 PDF 上传至 MinerU HTTP | 无 pypdf API | HTTP 错误/坏 JSON/空内容抛 `MineruError`，`_read_pdf` 记录 `mineru_error` 后回退内置解析 | `mineru_timeout` 默认 180s；仍需先过 `_guard_pdf_input` | 不绕过输入文件头/大小检查 |
| 12 | `bidcraft/parsing/ocr.py::ocr_pdf` | `_read_pdf` 对空白页/无文本 PDF 调用 | 用户 PDF | 无 pypdf API；`pdftoppm` + `tesseract` 子进程 | 子进程超时/失败 `OcrError`/`OcrUnavailable` 记入 meta，不伪装通过；失败页面 warning | `ocr_max_pages` 默认 100、`ocr_timeout`、每页独立渲染 | 已有超时/隔离机制保留；不将 OCR 未识别当作内容合规 |
| 13 | `bidcraft/export/pdf.py` | DOCX → PDF 导出 | 本项目生成的 DOCX | 无 pypdf API；LibreOffice/pdftotext 子进程 | `PdfExportError` | 导出超时配置 | 属导出链路，不涉及不可信 PDF 解析；本轮未修改 |

补充检索结果：

- 全仓库生产代码没有 `PIL`/`ImageMath` 类的无关调用；`PdfWriter`/`PdfMerger` 仅在测试 fixture/脚本辅助中使用（如 `tests/test_ocr.py`、`tests/test_pypdf_dependency_security.py`），没有生产 PDF 合并、拆分、旋转、加密/解密入口。
- 没有发现用户可控路径直接拼接后交给 pypdf；所有来源文件来自项目目录/用户目录固定根下的安全文件名/暂存路径。

## 3. 针对 CVE-2026-150312 的实际风险判断

1. **依赖版本受影响**：`pypdf 7.1.0` 在官方公告影响范围 `< 7.2.0` 内。
2. **漏洞路径可达性**：用户上传 PDF 可经招标上传、个人知识库上传、证书识别 PDF、交付质检等入口进入文档解析；`pypdf.PdfReader` 解析不可信 PDF 时会解析 CMap/对象结构，**属于真实输入路径**，因此不能以“未直接调用某 API”为由忽略本 CVE。
3. **实际暴露面**：在升级前，恶意 PDF 通过 CMap 引起的大量内存分配可导致解析请求/worker 进程内存耗尽，影响单进程服务稳定性；本次通过升级官方修复版 `7.2.0` 消除该已知漏洞。
4. **纵深防御**：即使依赖已修复，仍保留输入文件头/大小/页数/超时子进程隔离与异常安全失败，降低未来解析类漏洞或资源耗尽风险。

## 4. 本次最小安全整改清单

| 文件 | 函数/Symbol | 整改 |
|---|---|---|
| `pyproject.toml` | `dependencies` | `pypdf>=4.2` → `pypdf==7.2.0`（官方正式修复版本，明确版本约束） |
| `uv.lock` | `pypdf` package | `7.1.0` → `7.2.0`（仅该依赖及对应 sdist/wheel 哈希变化，`uv lock --upgrade-package pypdf` 生成） |
| `bidcraft/config.py` | `DEFAULT_MAX_PDF_UPLOAD_BYTES` / `DEFAULT_PDF_MAX_PAGES` / `DEFAULT_PDF_PARSE_TIMEOUT`、`Settings` | 新增 PDF 输入/解析安全边界配置（默认 50MB、2000 页、30s，可分别用 `BIDCRAFT_MAX_PDF_UPLOAD_BYTES` / `BIDCRAFT_PDF_MAX_PAGES` / `BIDCRAFT_PDF_PARSE_TIMEOUT` 覆盖并钳制） |
| `bidcraft/parsing/loader.py` | `PdfParseError` / `PdfParseTimeout` / `_guard_pdf_input` | 拒绝空文件、超大小 PDF、无 `%PDF-` 文件头（前 1024 字节）的伪装/损坏 PDF |
| `bidcraft/parsing/loader.py` | `_extract_pdf_core` / `_run_pdf_worker` / `_pdf_worker_entry` | pypdf/pdfplumber 提取移入独立子进程，`subprocess.run(timeout=pdf_parse_timeout)` 超时强制终止；异常/崩溃安全失败；按 `pdf_max_pages` 限页并记录 `pdf_total_pages`/`pdf_pages_truncated`；worker 返回格式校验；错误消息空值回退异常类型 |
| `bidcraft/parsing/loader.py` | `_read_pdf` | 先 `_guard_pdf_input`，再 MinerU 或隔离子进程解析；保留 OCR 失败记录；不改变现有 MinerU/OCR 失败回退语义 |
| `bidcraft/evaluation/delivery_quality.py` | `_PdfDocument.__init__` / `build_delivery_report` | 加入 `_guard_pdf_input`、pdfplumber 页数上限（`limit+1` 探测）、初始化异常关闭资源；解析异常响应脱敏为稳定 422 文案，详情仅记服务端日志 |

未修改 pypdf 之外的依赖、未修改 Pillow 依赖、未修改 PR #28 代码/提交、未修改安全门禁或增加漏洞豁免。

## 5. 残余风险与边界

1. **交付质检 PDF 解析仍为 sync 进程内 pdfplumber**：已受上传 50MB、文件头/magic、最大页数 2000 和异常捕获保护；未把 `pdfplumber` 同样迁入超时子进程。当前不涉及 pypdf CVE；建议后续在 PDF 质量检查耗时增长时纳入统一解析子进程/异步改造（非本次阻断项）。
2. **HTTP 招标上传解析仍在请求内同步等待**：PDF 提取本身已有 30s 硬超时与子进程隔离，OCR 有独立超时/页数限制；但不改变既有上传接口同步语义（避免扩大本次改动范围）。
3. **真实恶意 PDF 样本**：本次安全测试使用本地构造的 CMap/递归/截断/加密/中文等多类受控 PDF 样本，未将未知来源恶意样本上传生产环境；真实客户环境仍需持续监控与审计。
4. **Pillow CVE-2026-137940 未在本专项处理**：`pip-audit` 仍如实失败，后续需按 Pillow 上游正式修复版本独立升级；不将本专项 PASS 表述为整体依赖安全通过。
5. **pypdf 7.2.0 较新版本**：PyPI 已有 7.4.2，但本专项按官方确认的首个修复版本 `7.2.0` 做最小变更；后续升级到更高版本需另行评估兼容与依赖安全。
