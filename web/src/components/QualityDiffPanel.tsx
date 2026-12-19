import { useEffect, useState } from 'react'
import { GitCompareArrows } from 'lucide-react'
import { getQualityReportDiff, listEvaluationReports } from '../api/evaluation'
import { Badge } from './Badge'
import { Button } from './Button'
import { EmptyState } from './Feedback'
import { messageOf } from '../lib/http'
import type { QualityReport, QualityReportDiff, QualityReportDiffItem } from '../lib/types'

const BUCKET_LABEL: Record<string, string> = {
  added: '新增问题',
  fixed: '已修复',
  persisting: '持续存在',
  reopened: '重新出现',
  escalated: '风险升级',
  deescalated: '风险降低',
  unmatched: '无法确定对应关系',
}

function itemFinding(item: QualityReportDiffItem) {
  return item.to_finding || item.from_finding || item.finding || null
}

function itemTitle(item: QualityReportDiffItem): string {
  const finding = itemFinding(item)
  return finding?.title || item.title || String(item.reason || '问题')
}

/**
 * 质检报告多版本差异（v0.35.0 P0-03）：选择版本 A → 版本 B，展示总问题变化、
 * 各分类（新增/修复/遗留/重开/升降级/无法对应）与维度分变化。只读快照比较。
 */
export function QualityDiffPanel({ projectRef }: { projectRef: string }) {
  const [reports, setReports] = useState<QualityReport[]>([])
  const [fromId, setFromId] = useState('')
  const [toId, setToId] = useState('')
  const [diff, setDiff] = useState<QualityReportDiff | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    let cancelled = false
    void (async () => {
      try {
        const list = await listEvaluationReports(projectRef, 50)
        if (cancelled) return
        const arr = Array.isArray(list) ? list : []
        setReports(arr)
        if (arr.length >= 2) {
          setFromId(arr[1].id)
          setToId(arr[0].id)
        }
      } catch {
        // 初次加载失败保持空态，不打断宿主页面
      }
    })()
    return () => {
      cancelled = true
    }
  }, [projectRef])

  async function compare() {
    if (!fromId || !toId || fromId === toId) {
      setError('请选择两个不同的报告版本进行比较')
      return
    }
    setLoading(true)
    setError('')
    try {
      setDiff(await getQualityReportDiff(projectRef, fromId, toId))
    } catch (err) {
      setDiff(null)
      setError(messageOf(err))
    } finally {
      setLoading(false)
    }
  }

  const summary = diff?.summary || {}

  return (
    <section className="panel" aria-labelledby="quality-diff-title">
      <div className="panel-head">
        <h3 id="quality-diff-title">
          <GitCompareArrows size={16} /> 质量报告版本比较
        </h3>
        <div className="panel-actions">
          <select
            aria-label="基准版本 A"
            value={fromId}
            onChange={(event) => setFromId(event.target.value)}
          >
            <option value="">版本 A</option>
            {reports.map((report) => (
              <option key={report.id} value={report.id}>
                v{report.report_version} · {report.source === 'delivery' ? '交付文件质检' : '项目质量'}
              </option>
            ))}
          </select>
          <span aria-hidden>→</span>
          <select
            aria-label="目标版本 B"
            value={toId}
            onChange={(event) => setToId(event.target.value)}
          >
            <option value="">版本 B</option>
            {reports.map((report) => (
              <option key={report.id} value={report.id}>
                v{report.report_version} · {report.source === 'delivery' ? '交付文件质检' : '项目质量'}
              </option>
            ))}
          </select>
          <Button size="sm" variant="primary" loading={loading} onClick={() => void compare()}>
            比较
          </Button>
        </div>
      </div>
      {error && (
        <div className="inline-error">
          {error}
        </div>
      )}
      {reports.length < 2 && !error && (
        <EmptyState icon={GitCompareArrows} title="至少需要两份报告" description="生成两次质检报告后可比较版本差异。" />
      )}
      {diff && (
        <div className="quality-diff">
          <div className="quality-diff-summary">
            <span className="mono">总问题 {String(summary.total_from)} → {String(summary.total_to)}</span>
            <Badge tone="success">已修复 {String(summary.fixed)}</Badge>
            <Badge tone="danger">新增 {String(summary.added)}</Badge>
            <Badge tone="warn">持续 {String(summary.persisting)}</Badge>
            <Badge tone="warn">重现 {String(summary.reopened)}</Badge>
            <Badge tone="danger">升级 {String(summary.escalated)}</Badge>
            <Badge tone="info">降级 {String(summary.deescalated)}</Badge>
            <Badge tone="neutral">无法对应 {String(summary.unmatched)}</Badge>
            <Badge tone={Number(summary.blocking_to || 0) > 0 ? 'danger' : 'success'}>
              阻断问题 {String(summary.blocking_from)} → {String(summary.blocking_to)}
            </Badge>
            <span className="mono">综合分变化 {String(summary.score_delta)}</span>
            {diff.digest && (
              <span className="subtle mono" title={diff.digest}>
                指纹 {diff.digest.slice(0, 12)}…
              </span>
            )}
          </div>
          {Array.isArray(diff.dimensions) && diff.dimensions.length > 0 && (
            <ul className="quality-diff-dimensions">
              {diff.dimensions.map((row) => (
                <li key={String(row.key)}>
                  <strong>{String(row.label || row.key)}</strong>
                  <span className="mono">
                    {String(row.from_score ?? '—')} → {String(row.to_score ?? '—')}
                    {typeof row.delta === 'number' ? `（${row.delta >= 0 ? '+' : ''}${row.delta}）` : ''}
                  </span>
                </li>
              ))}
            </ul>
          )}
          {diff.findings && (
            <div className="quality-diff-buckets">
              {(
                [
                  'added',
                  'fixed',
                  'persisting',
                  'reopened',
                  'escalated',
                  'deescalated',
                  'unmatched',
                ] as const
              ).map((bucket) => {
                const items = diff.findings[bucket] || []
                if (items.length === 0) return null
                return (
                  <div key={bucket} className="quality-diff-bucket">
                    <h4>
                      {BUCKET_LABEL[bucket]}（{items.length}）
                    </h4>
                    <ul>
                      {items.map((item, index) => {
                        const finding = itemFinding(item)
                        return (
                          <li key={`${bucket}-${finding?.id || index}`}>
                            <span>{itemTitle(item)}</span>
                            {item.level_to && (
                              <span className="subtle">
                                {' '}
                                {item.level_from ? `${item.level_from} → ` : ''}
                                {item.level_to}
                              </span>
                            )}
                            {item.reason && <span className="subtle"> · {item.reason}</span>}
                            {item.side && (
                              <span className="subtle">
                                {' '}
                                · {item.side === 'from' ? '仅旧版本存在' : '仅新版本存在'}
                              </span>
                            )}
                          </li>
                        )
                      })}
                    </ul>
                  </div>
                )
              })}
            </div>
          )}
        </div>
      )}
    </section>
  )
}
