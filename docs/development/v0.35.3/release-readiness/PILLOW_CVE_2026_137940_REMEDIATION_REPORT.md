# Pillow CVE-2026-137940 临时缓解与可达性报告（PILLOW_CVE_2026_137940_REMEDIATION_REPORT）

日期：2026-12-22（UTC）
最终结论：**CONDITIONAL PASS**（漏洞代码路径当前不可达，已落实并验证临时缓解；但无正式修复版本， pip-audit 仍失败，需负责人接受临时风险并等待上游发版）

## 1. 审查基线与范围

- 远程 main：`6ff65a03da130b55e83fef38de65611ffd62940a`（执行时重新 fetch 确认未变化）。
- 修复分支：`fix/pillow-cve-2026-137940`（从 main 创建，未 force push）。
- 本轮未合并 PR、未直接推送 main、未创建 Tag/Release、未部署、未执行生产迁移。
- `pyproject.toml`/`uv.lock` 未修改：当前仍锁 `Pillow 13.0.0`。

## 2. 漏洞与上游修复事实

- 官方公告：GHSA-rr9w-vmjp-9cg9 / CVE-2026-137940，medium，`Pillow <= 13.0.0` 受影响，**Patched versions: None**。
- 机制：`ImageMath` 的 `DIV_I`/`MOD_I` 只检查除数非零；mode `I` 的 `INT32_MIN / -1` 或 `% -1` 触发整数溢出/SIGFPE，可由恶意 TIFF 构造 mode I 图像触发。
- 上游修复：`f1d7ae17507a9131ee5f7599dd045a6ef4d40e08`，message `Avoid overflow in ImageMath I mode division and modulo by -1 (#10641)`，已合入 upstream main；diff 覆盖 `DIV_I`、`MOD_I` 的 INT32_MIN/-1 边界，并新增 `test_binary_int32_min`。
- 正式发行状态：PyPI JSON 与 GitHub Releases 实测最新正式版仍是 **13.0.0**（发布于 2026-10-16），PyPI 上不存在 13.0.1/13.1.0/13.2.0 等修复版。公告尚未更新 patched versions。
- 结论：修复提交存在，但**没有正式发行包**；不得把 upstream commit 当生产依赖，也不能添加无依据 pip-audit 豁免。

## 3. BidCraft 调用链与可达性

生产代码调用点（完整搜索 `bidcraft/`）：

- `bidcraft/anonymization.py`：`Image.open(bytes)` → `verify()` / `width,height`（人工替换图片校验）；`_ocr_runner` → Tesseract OCR（子进程），不经 Pillow ImageMath。
- `bidcraft/documents/anonymize.py`：`Image.open(bytes)` → `width,height`（DOCX 图片尺寸记录）。
- `bidcraft/similarity/image.py`：`Image.open(bytes).convert("L").resize(...)`（感知哈希）。
- `bidcraft/images.py`：`Image.new("RGB")` / `ImageDraw`（生成图片）。
- `bidcraft/rules/expr.py` 有受限 `eval` 但属于规则表达式引擎，与 Pillow ImageMath 无关。

结果：**未发现 `PIL.ImageMath`、`lambda_eval`、`unsafe_eval`、`ImageMath.eval` 调用，也没有任何整数除法/取模作用在 mode I 图像像素上**。完整用户输入 → 解析 → Pillow → 处理链中不存在 DIV_I/MOD_I；因此 CVE 的 SIGFPE 原语在当前业务代码不可达。OCR 通过独立 `tesseract` 子进程执行，也不调用 Pillow ImageMath。

## 4. 临时缓解措施（本轮已实施）

文件：`bidcraft/anonymization.py`、`tests/test_pillow_cve_2026_137940.py`。

- 人工替换图片格式继续限制扩展名 PNG/JPG/GIF/BMP/WEBP；按真实解码格式做白名单校验（拒绝 TIFF、后缀伪装及任何其他格式）。
- 新增模式白名单：`1/L/LA/P/RGB/RGBA/CMYK/YCbCr`，拒绝 mode I/F 等可能进入 Pillow 整数数学路径或高内存占用的非常规栅格模式。
- 新增像素上限 `MAX_IMAGE_REPLACEMENT_PIXELS = 16_000_000`（与 `bidcraft/images.py` 既有生成/上传上限一致），拒绝超大输入。
- `validate_replacement_image` 返回 `format/mode`；`replace_image` 当前未把 `mode` 单独持久化到图片/审计字段，审核仍以 `ocr_status`、`replacement_sha256`、`verdict` 与审计事件为准。
- 专项测试：
  - AST 断言生产代码不引用 `ImageMath/lambda_eval/unsafe_eval`。
  - 独立子进程验证当前 Pillow 13.0.0 的 INT32_MIN % -1 会 SIGFPE（子进程崩溃不传播 pytest 主进程）。
  - TIFF/mode I 替换图片被拒绝；合法 PNG/RGB 通过；像素数上限生效。
  - 图片替换、匿名化、图片复核门禁、交付格式策略等回归共 **33 passed**（含专项 4 用例）；扩展至 OCR/交付共 **62 passed**。
- 全仓 ruff：`ruff check bidcraft tests scripts` → All checks passed。
- `uv lock --check` → exit 0。

上述缓解只降低实际可达性与资源风险，**不能消除依赖版本漏洞，也不能让 pip-audit 通过**。

## 5. pip-audit 与 CI 状态

- 修复前（main、PR #25 run `50960138571`/`50960129909`）：`pillow 13.0.0 CVE-2026-137940`，安全审计失败，report job 级联失败。
- 修复后（本临时缓解分支，依赖未变）：本地 `uv export --frozen ... && pip-audit` 仍报同样 1 个漏洞；这是**预期且必须如实保留**的失败状态。
- PR #27 实际 CI：PR run `51100362759`（pull_request，@`66517e1`，2026-12-22T16:07:15Z 完成）与 push run `51100343371`（attempt 2，@`66517e1`，2026-12-22T16:45:59Z 完成）均只剩预期内失败：`security (dependency audit)` failure（`pillow 13.0.0 CVE-2026-137940`）、`report (CI_REPORT.md)` 级联 failure、release evidence validation/decision 2 skipped；其余 14/18 jobs（python lint/pytest、postgres、pg-compat ×4、web、docker、docx、bandit、secret scan、reliability ×2）全部 success。
- 首轮 PR run `51100343371` attempt 1 的 `python (pytest + regression)` 另出现与补丁无关的 `tests/test_v0344_sqlite_lease.py::test_sqlite_lease_refresh_extends_expiry` 50ms TTL 时序偶发失败，本地单独复跑 13 passed/1 skipped，重跑后 pytest 全量通过；未修改该无关测试，也未弱化门禁。
- 独立代码与安全审查（PR #27 @`727260f`）：结论 CONDITIONAL PASS，未发现图片复核门禁绕过或 CVE 路径可达；提出格式白名单、合法模式兼容、AST 加固与报告口径等改进，均已在本轮提交修复并重新验证。
- 因无正式修复版，完整 PR/Push CI 的 dependency audit 必然仍失败；本轮不把旧 main CI 的绿色结果当当前结论，不声称 CI 已恢复。
- 创建安全修复 PR 后，以该 PR 的实际 CI Run 为准；若仍失败，保持 FAIL/BLOCKED 记录，不绕过门禁。

## 6. 剩余风险与负责人决策

- 剩余风险：依赖数据库中 Pillow 13.0.0 仍为受影响版本；若未来出现新的调用链把不可信 mode I/TIFF 输入传给 ImageMath，当前缓解可能被绕过。官方尚未发布正式修复包。
- 临时缓解可操作性：通过替换图片入口强校验 + 无 ImageMath 调用 + 子进程隔离测试降低风险；OCR 本身已是子进程边界。
- 负责人需决策：是否接受当前临时风险并等待上游正式发版；是否要求更严格的进程级图像隔离或禁用 TIFF 文档内嵌图片扫描。
- 后续正式修复：一旦 PyPI 有修复版，另做小 PR 升级 `pyproject.toml` + `uv.lock`，恢复 pip-audit，再重新审查 PR #25；不得在本轮通过手工删除历史失败记录“修复”门禁。

## 7. 结论

**CONDITIONAL PASS**：已确认漏洞机制、上游修复状态与当前不可达性，并落实可验证临时缓解；但**没有正式修复版本，pip-audit 仍失败**，因此不能宣称 CVE 已修复，不能宣称完整 CI 绿，也不能自动合并 PR #25 或进入 v0.35.3 正式发布。需要负责人接受临时风险并等待上游发行版后完成依赖升级。
