# 上传、删除、重解析事务可靠性（v0.35.5）

## 上传
`POST /projects/{ref}/sources` 接收 `parse_policy`（Form）。`add_source` 使用 `stage_file` 绑定数据库事务，失败时回滚清理暂存文件、`_discard_source` 删除失败来源；`require_llm` 失败返回 409 且不留来源/事实记录；`compat` 保留旧行为但状态明确为 `RULES_ONLY/LLM_FALLBACK`。

## 删除与重建
先做 `_project`/`_require_write` 与项目归属校验；`parse_policy` 经 Query 传入。剩余来源重建在纯计算阶段完成，再与删除动作在同一短写事务提交；`persist_parse(expected_sources=...)` 核对来源集合与校验和，失败回滚，原件与台账均不变。

## 重解析
保留「短读事务 → 纯解析 → 短写事务」，请求体可传 `parse_policy`，解析策略经 ContextVar 传递，保持 `parse_documents(package_name, source_specs)` 两位置参数兼容性能回归测试。写事务核对解析前快照（id/checksum/stored_path），若期间源文件被删除或替换返回 409，旧结果不得覆盖新状态；事实按唯一 key 幂等更新。

## 前端确认时序
`SourcesTab` 无模型/离线/关闭时上传前确认并传 `allow_rules_fallback`；有模型时先 `require_llm`，后端 409 且不写入业务状态，前端再弹出“本次解析未使用大模型”确认后才以 `allow_rules_fallback` 重试。删除/重解析同样先失败的 `require_llm`，取消不发生不可逆变更。
