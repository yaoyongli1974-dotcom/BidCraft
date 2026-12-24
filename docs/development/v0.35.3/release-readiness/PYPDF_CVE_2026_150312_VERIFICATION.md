# pypdf CVE-2026-150312 官方修复版本核验报告

## 1. 核验基线

| 项目 | 值 |
|---|---|
| 仓库 | `https://github.com/yaoyongli1974-dotcom/BidCraft` |
| 核验时远程 `main` | `3eb272035b4fedaaaa7cf4a290cb9b06f0331c10` |
| 核验日期 | 2026-12-24 |
| 漏洞编号 | `CVE-2026-150312` |
| GitHub Advisory | `GHSA-vxwm-8m4v-3m2w`（https://github.com/advisories/GHSA-vxwm-8m4v-3m2w） |
| 受影响依赖 | `pypdf`（当前锁定 `7.1.0`） |
| 漏洞标题 | pypdf before 7.2.0 Excessive Memory Usage via CMap Parsing |
| CWE | CWE-770（Allocation of Resources Without Limits or Throttling） |
| 公告严重级别 | GitHub Advisory: **high**；OSV CVSS 4.0：`AV:N/AC:L/AT:N/PR:N/UI:N/VC:N/VI:N/VA:H/SC:N/SI:N/SA:N` |

## 2. 官方公告与影响范围

OSV（`https://api.osv.dev/v1/vulns/CVE-2026-150312`）与 GitHub Advisory 查询结果一致：

- 漏洞机制：在 `< 7.2.0` 的 pypdf 中，恶意 PDF 可通过构造超大 CMap 条目，在条目被拒绝之前先发生拆分，造成大量内存分配，最终导致服务拒绝服务（DoS / 资源耗尽）。
- 影响版本范围：`pypdf < 7.2.0`。OSV 明确列出受影响的 7.1.x 版本包含 **`7.1.0`**、`7.1.1` 等。
- 修复版本：**`7.2.0`**（GitHub Advisory `first_patched_version = 7.2.0`；OSV fixed event `7.2.0`）。
- 修复提交（OSV ranges `fixed`）：`1aa10eccead290884dde46849bead23ed0fdee2a`。
- 公告参考链接：
  - https://github.com/advisories/GHSA-vxwm-8m4v-3m2w
  - https://github.com/CVEProject/cvelistV5/tree/main/cves/2026/150xxx/CVE-2026-150312.json
  - https://nvd.nist.gov/vuln/detail/CVE-2026-150312
  - https://github.com/py-pdf/pypdf/security/advisories/GHSA-vxwm-8m4v-3m2w

## 3. pypdf GitHub Release、Tag 与修复提交关系

查询 `https://api.github.com/repos/py-pdf/pypdf/releases/tags/7.2.0` 与 Git 对象 API：

| 项目 | 实际值 |
|---|---|
| Release Tag | `7.2.0` |
| Release 名称/发布时间 | `Version 7.2.0, 2026-11-26` / `2026-11-26T15:38:40Z` |
| Release URL | https://github.com/py-pdf/pypdf/releases/tag/7.2.0 |
| Draft / Prerelease | `false` / `false`（官方正式稳定版） |
| 标注 Tag 对象 SHA | `23829a7a81026242e45f90639ad0fdfdef6de9ee`（type=`tag`） |
| Tag 指向 commit SHA | `1aa10eccead290884dde46849bead23ed0fdee2a` |
| OSV 修复提交 | `1aa10eccead290884dde46849bead23ed0fdee2a` |
| Compare `1aa10ec...7.2.0` | `status=identical`，`merge_base_commit=1aa10eccead290884dde46849bead23ed0fdee2a` |

Release Notes 的 Security (SEC) 部分明确包含：

- `Avoid cmap data splitting before size validation (#4531)`
- 同一版本还包含 `Limit memory for embedded files dictionary API (#4533)`、`Limit size of indexed color space lookup tables (#4532)`。

结论：OSV 指定的修复提交就是官方 `7.2.0` Release Tag 指向的生产提交，`7.2.0` 为官方正式发布版本，不是 main 分支未发布提交或预发布版。

## 4. PyPI 正式发行文件核验

查询 `https://pypi.org/pypi/pypdf/json`：

| 版本 | 文件 | 上传时间（UTC） | yanked | SHA256 |
|---|---|---|---|---|
| `7.1.0` | `pypdf-7.1.0.tar.gz` | 2026-11-13T12:23:18.629841Z | false | `ca3fa902369e98a6d2cb7b56396de902b72ef9bb3c1e8706c1bfc7d8bd0cf0d7` |
| `7.1.0` | `pypdf-7.1.0-py3-none-any.whl` | 2026-11-13T12:23:16.777220Z | false | `47cca6b24bdcf4c4d65b5f7b8b972535c61710a061261e737688777cfd9a7bfb` |
| **`7.2.0`** | `pypdf-7.2.0.tar.gz` | 2026-11-26T15:38:53.825482Z | **false** | `b2c637b6f0be3def1f762fd8be20118736bafdffc75badab80db003d7a9ed110` |
| **`7.2.0`** | `pypdf-7.2.0-py3-none-any.whl` | 2026-11-26T15:38:52.262761Z | **false** | `5edb9b033dd55cecead9303370e6854c1a3b979669bde1c46024cde0228405b1` |

额外核验：

- 7.2.0 sdist 实际下载后 `sha256sum` 为 `b2c637b6f0be3def1f762fd8be20118736bafdffc75badab80db003d7a9ed110`，与 PyPI JSON 及 `uv.lock` 中记录一致；
- sdist URL 为 HTTPS：`https://files.pythonhosted.org/packages/89/7b/5dff016bef001c3556c5fdd7645ec80251b78bb496b049d2ab9ec497b087/pypdf-7.2.0.tar.gz`；
- 7.2.0 及其发行文件未被 yanked，未撤回；
- 核验时 PyPI 最新版本为 `7.4.2`，但本专项按任务书与最小变更原则采用首个官方确认修复版本 `7.2.0`（该版本仍可从 PyPI 正常获取且未被 yanked），未引入其他无关版本升级。

## 5. 核验结论

**T1 PASS。**

- `7.1.0` 属于官方公告受影响版本；
- `7.2.0` 是官方正式发布版本，GitHub Release Tag 与修复提交一致；
- PyPI `7.2.0` 发行文件存在、未 yanked、SHA256 有效且与锁文件可核对；
- 满足进入 T3 依赖升级的前置条件。
