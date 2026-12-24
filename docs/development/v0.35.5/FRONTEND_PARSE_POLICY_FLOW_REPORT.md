# 前端解析策略交互修复报告

日期：2026-12-24
基线 main：`b32caa3349c5fbc01938a3b3ea48eab210f907f9`
PR #30 原始 HEAD：`cb47e3d82265433546238d3fbe134f9735379543`
修复分支：`security/v0355-pr30-premerge-hardening`

## 1. 修复前缺陷

`SourcesTab.tsx` 虽然计算了 `preflightPolicy`，但上传/重解析/删除仍统一调用
`runWithFallbackPolicy()`：它总是先发 `require_llm`，再捕获 409 提示回退后重发
`allow_rules_fallback`。导致：

- 用户已在无模型预检弹窗确认允许规则解析后，仍先发一次 `require_llm` 并再次弹确认；
- 上传/删除重建/重新解析的确认时序不一致；
- 前端请求策略与用户确认结果不一致。

## 2. 修复内容

- `web/src/api/project.ts`：`ParsePolicy` 扩展为 `compat | require_llm | allow_rules_fallback`；
  `uploadSource/deleteSource/parseProject` 支持显式策略参数；重解析改为 query 参数
  `?parse_policy=`（后端同时兼容 JSON body 对象）。
- `web/src/pages/tabs/SourcesTab.tsx`：
  - 新增 `runWithPolicy(run, policy)`：
    - 预检已确认允许规则回退（无模型/离线/parse_llm 关闭）→ 直接执行一次
      `allow_rules_fallback`，不再请求 `require_llm`、不再重复确认；
    - 模型可用 → 直接执行 `require_llm`，不自动降级；
  - 仅当 `require_llm` 返回后端 409 `LLM_REQUIRED_FAILED` 时，弹出“本次解析未使用大模型”
    明确确认：用户同意后重试 `allow_rules_fallback`；取消则不发生规则回退写入；
  - 上传、删除重建、重新解析统一使用上述时序；取消/失败时不刷新伪成功状态；
  - 后端 409 不被误报为成功，错误按真实状态展示。
- 后端 `POST /projects/{ref}/parse` 支持 query `parse_policy` 与 JSON body
  `{ "parse_policy": ... }`，与前端请求保持一致；原有不传策略兼容行为不变。

## 3. 时序

```text
无模型/离线/关闭解析:
  预检确认 → allow_rules_fallback → 直接执行（仅一次确认）

模型可用:
  require_llm → 成功：完成
             → 409 LLM_REQUIRED_FAILED：
                  弹回退确认 → 取消：无写入，结束
                             → 同意：allow_rules_fallback 重试
```

## 4. 验证

`web/src/pages/tabs/SourcesTab.llmConfirm.test.tsx` 共 9 项全部通过：

- 未配置大模型上传：先确认，取消不上传；确认后只调用一次 `allow_rules_fallback`；
- 大模型解析关闭：先确认，确认后直接 `allow_rules_fallback`；
- 已配置模型成功：只调用 `require_llm`，无确认弹窗；
- `require_llm` 409：第一次请求后弹回退确认，确认后重试 `allow_rules_fallback`；取消则
  不刷新、不写入；
- 重新解析未配置模型：确认取消不调用；确认后直接 `allow_rules_fallback`；
- 删除重建 `require_llm` 409：删除前确认、同意后重试 `allow_rules_fallback`，取消不删除；
- 上传/删除/重解析请求策略参数与后端一致。

`npx tsc --noEmit` 与 `npm run build` 通过；`npx vitest run` 9 项通过。
