# R4 依赖与安全隐患报告（DEPENDENCY SECURITY REPORT）

日期：2026-12-22
范围：v0.35.3 发布准备度验收项 R4（依赖漏洞与待处理升级）
基线：main @ `6ff65a03da130b55e83fef38de65611ffd62940a`
结论状态：**BLOCKED**

> 本轮未合并、未更新任何 Dependabot PR，未生成 SBOM。所有状态为观测结果，不代表放行。

## 1. 待处理 Dependabot PR（11 个，全部 base = main）

| PR | 类别 | 观测到的检查状态 |
| --- | --- | --- |
| #1 | action major | green / 36 checks |
| #2 | action major | green / 36 checks |
| #20 | action major | green / 36 checks |
| #3 | action major | 18 success |
| #4 | action major | 含 report/release-evidence 失败 |
| #12 | npm major | 含 report/release-evidence 失败 |
| #14 | npm major | 含 report/release-evidence 失败 |
| #5 | action major | 有失败项 |
| #10 | action major | 有失败项 |
| #15 | npm major | 有失败项 |
| #21 | npm major | 有失败项 |

合计 **11 个 open Dependabot PR**：`#1,#2,#3,#4,#5,#10,#12,#14,#15,#20,#21`，base 均为 `main`。

## 2. 主要升级内容（待决策，未合并）

- GitHub Actions major：`setup-uv 5→7`、`checkout 4→7`、`setup-node 4→7`、`upload-artifact 4→7`、`action-gh-release 2→3`。
- 前端 major：`react`/`@types/react 18→19`、`jest-dom 7→8`、`@types/node 22→26`、`lucide-react 0.x→1.x`。
- 分组补丁：Python group 12 patches、npm group 7 patches。

## 3. 漏洞扫描实测

- npm（在 `web/` 下执行）：
  - `npm audit --omit=dev --audit-level=high --json` → **0 vulnerabilities**（production）
  - 完整 `npm audit --json` → **0 vulnerabilities**（含 dev）
  - 结论：审计时刻 npm 依赖树无已知漏洞。
- main CI security dependency audit：**green**。
- GitHub 安全 API：
  - Dependabot alerts API → **403，`Dependabot alerts are disabled`**（无法查看公开告警）。
  - Code scanning alerts → **404，no analysis**（无分析结果）。
  - Secret scanning alerts → **404，disabled**（未启用）。
- `uv.lock --check` → exit 0；`uv.lock` 当前 `bidcraft` 版本 **0.35.3**。
- `web/package-lock.json` 当前锁定：React **18.3.1**、`@types/react` **18.3.31**、`@types/node` **22.20.5**、`jest-dom` **7.0.1**、`lucide` **0.468.0**（即尚未应用上述 major 升级）。
- **未生成 SBOM**。

## 4. 阻塞原因

R4 = BLOCKED，原因并非“已确认有漏洞”，而是：

1. **安全告警不可见**：Dependabot alerts 被禁用（403），code/secret scanning 无结果（404）；因此无法确认仓库/依赖整体安全状态，npm audit 的 0 漏洞不能替代平台级告警可见性。
2. **待决策升级且部分 CI 失败**：11 个 open PR 涉及多项 major 升级，其中 #4/#12/#14 有 report/release-evidence 失败，#5/#10/#15/#21 有失败项；在决策与修复前不能放行。

## 5. 影响、处置与残余风险

- **影响**：无法对 v0.35.3 给出“依赖/安全无阻断”的结论；安全姿态不可完整验证。
- **处置**：保持 BLOCKED；不标记为 ACCEPTED_RISK；不合并/更新任何 Dependabot PR；不生成 SBOM（除非负责人另行要求）。
- **残余风险**：未启用告警可能隐藏真实漏洞；major 升级可能带来兼容性变化与 CI 不稳定。
- **责任角色**：安全/依赖负责人（告警可见性）+ 维护负责人（升级决策与 CI 修复）。
- **负责人需决策**：启用 Dependabot alerts（并视需要 code/secret scanning），或给出明确的“接受依赖风险”决策；逐 PR 决定合并/延后并修复失败检查；是否需要 SBOM。
- **发布影响**：整体发布结论受此阻塞（见 `RELEASE_READINESS_REPORT.md`）。

## 6. 2026-12-23 更新（PR #27 合并后的当前安全状态）

> 本节记录 PR #27 合并至 main 后的最新实测事实；第 1–5 节为 2026-12-22 初次审查的历史记录，不覆盖。

- 当前 main：`3eb272035b4fedaaaa7cf4a290cb9b06f0331c10`（PR #27 merge commit，合并时间 `2026-12-23T14:36:25Z`）。
- PR #27（`fix/pillow-cve-2026-137940`）已合并临时缓解：
  - 官方漏洞 **CVE-2026-137940 / GHSA-rr9w-vmjp-9cg9** 影响 `Pillow <= 13.0.0`，PyPI 最新正式版仍为 `13.0.0`，**无正式修复版本**。
  - 生产代码无 `ImageMath` DIV_I/MOD_I 调用路径；人工替换图片入口增加格式白名单（PNG/JPEG/GIF/BMP/WEBP，拒绝 TIFF）、模式白名单（排除 mode I/F）和 16,000,000 像素上限；OCR 走独立 tesseract 子进程。
  - PR #27 完整证据见 `docs/development/v0.35.3/release-readiness/PILLOW_CVE_2026_137940_REMEDIATION_REPORT.md`。
- **pip-audit 失败证据保留（当前仍失败）**：`pillow 13.0.0 CVE-2026-137940`，matching main run `51357888971`（push @`3eb2720`，`2026-12-23T14:36:28Z → 14:55:59Z`）：
  - 18 jobs 中 14 success；`security (dependency audit)` **failure**；`report (CI_REPORT.md)` 级联 failure；`release evidence validation`、`release decision` skipped。
  - python lint/pytest、postgres、pg-compat ×4、web、docker、docx、bandit、secret scan、reliability ×2 均 success。
  - 这证明临时缓解已在 main 生效，但**依赖漏洞未消除，安全门禁仍未恢复绿色**。
- 2026-12-23T15:00Z 重新获取：11 个 open Dependabot PR（#1,#2,#3,#4,#5,#10,#12,#14,#15,#20,#21）仍全部 open，base 为 main；Dependabot alerts API 仍返回 403（`Dependabot alerts are disabled`）。
- **R4 状态保持 `BLOCKED`**；不得标记为 ACCEPTED_RISK，也不得用 npm audit 0 或临时缓解掩盖 pip-audit 失败。需负责人接受临时风险并等待 Pillow 正式修复版发布后完成依赖升级与门禁恢复。
