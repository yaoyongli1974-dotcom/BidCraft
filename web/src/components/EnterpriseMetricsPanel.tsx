import { useEffect, useState } from 'react'
import { BarChart3 } from 'lucide-react'
import { getEnterprises } from '../api/enterprise'
import { getEnterpriseBidMetrics, getProjectOutcome, setProjectOutcome } from '../api/enterpriseMetrics'
import { Badge } from './Badge'
import { Button } from './Button'
import { EmptyState } from './Feedback'
import { messageOf } from '../lib/http'
import { useToast } from '../context/useToast'
import type { Enterprise, EnterpriseBidMetrics } from '../lib/types'

function rateText(value: unknown): string {
  if (value === null || value === undefined) return '无数据'
  if (typeof value === 'number' && Number.isFinite(value)) return `${(value * 100).toFixed(1)}%`
  return String(value)
}

/**
 * 企业投标经营分析（v0.35.0 P1-05）：指标全部来自己录入的真实投标结果；
 * 未录入结果显示「无数据」，不虚构 0%/默认中标率。
 */
export function EnterpriseMetricsPanel({ projectRef }: { projectRef?: string }) {
  const toast = useToast()
  const [enterprises, setEnterprises] = useState<Enterprise[]>([])
  const [selected, setSelected] = useState('')
  const [metrics, setMetrics] = useState<EnterpriseBidMetrics | null>(null)
  const [outcome, setOutcome] = useState('')
  const [reason, setReason] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    let cancelled = false
    void (async () => {
      try {
        const list = await getEnterprises()
        if (cancelled) return
        const arr = Array.isArray(list) ? list : []
        setEnterprises(arr)
        if (arr.length > 0) setSelected(arr[0].id)
      } catch {
        // 未登录企业空间或后端不可用时保持空态，不影响概览页
      }
      if (projectRef) {
        try {
          const existing = await getProjectOutcome(projectRef)
          if (!cancelled && existing) {
            setOutcome(String(existing.result || ''))
            setReason(String(existing.reason_text || ''))
          }
        } catch {
          // 无结果记录属正常情况
        }
      }
    })()
    return () => {
      cancelled = true
    }
  }, [projectRef])

  useEffect(() => {
    if (!selected) return
    let cancelled = false
    void (async () => {
      try {
        const data = await getEnterpriseBidMetrics(selected)
        if (!cancelled) {
          setMetrics(data)
          setError('')
        }
      } catch (err) {
        if (!cancelled) setError(messageOf(err))
      }
    })()
    return () => {
      cancelled = true
    }
  }, [selected])

  async function handleSaveOutcome() {
    if (!projectRef || !outcome) return
    setBusy(true)
    try {
      await setProjectOutcome(projectRef, { result: outcome, reason_text: reason.trim() })
      toast.success('投标结果已记录')
      if (selected) setMetrics(await getEnterpriseBidMetrics(selected))
    } catch (err) {
      toast.error('记录失败', messageOf(err))
    } finally {
      setBusy(false)
    }
  }

  const projects = metrics?.projects || {}
  const outcomes = metrics?.outcomes || {}
  const efficiency = metrics?.efficiency || {}
  const distributions = [
    ['按行业', metrics?.by_industry],
    ['按地区', metrics?.by_region],
    ['按项目类型', metrics?.by_project_type],
    ['按客户', metrics?.by_customer],
    ['按时间', metrics?.by_month],
    ['失标原因', metrics?.loss_reasons],
  ] as const

  return (
    <section className="panel" aria-labelledby="enterprise-metrics-title">
      <div className="panel-head">
        <h3 id="enterprise-metrics-title">
          <BarChart3 size={16} /> 企业投标经营分析
        </h3>
        {enterprises.length > 0 && (
          <select
            aria-label="选择企业"
            value={selected}
            onChange={(event) => setSelected(event.target.value)}
          >
            {enterprises.map((item) => (
              <option key={item.id} value={item.id}>
                {item.name}
              </option>
            ))}
          </select>
        )}
      </div>
      {error && (
        <div className="inline-error">
          {error}
        </div>
      )}
      {enterprises.length === 0 && (
        <EmptyState icon={BarChart3} title="尚未加入企业空间" description="创建或加入企业后可查看经营分析看板。" />
      )}
      {metrics && (
        <div className="metrics-board">
          <div className="metrics-totals">
            {[
              ['投标项目', projects.total],
              ['完成编制', projects.compiled],
              ['已交付', projects.delivered],
              ['已录入结果', outcomes.recorded],
              ['中标', outcomes.won],
              ['未中标', outcomes.lost],
              ['流标/废标', outcomes.failed],
              ['未录入（不推断）', outcomes.unrecorded],
              ['中标率', outcomes.measured ? rateText(outcomes.win_rate) : '无数据'],
            ].map(([label, value]) => (
              <div key={String(label)} className="metrics-tile">
                <span className="subtle">{label}</span>
                <strong>{value === null || value === undefined ? '无数据' : String(value)}</strong>
              </div>
            ))}
          </div>
          {Object.keys(efficiency).length > 0 && (
            <div className="metrics-efficiency">
              <h4>效率分析</h4>
              <ul>
                {Object.entries(efficiency).map(([key, value]) => (
                  <li key={key}>
                    {key}：{typeof value === 'object' && value !== null ? JSON.stringify(value) : String(value)}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {distributions.map(([label, rows]) =>
            rows && rows.length > 0 ? (
              <div key={label} className="metrics-dist">
                <h4>{label}</h4>
                <ul>
                  {rows.map((row, index) => (
                    <li key={index}>
                      {String(row.label || row.name || row.key || '—')}：{String(row.count ?? row.value ?? '—')}
                    </li>
                  ))}
                </ul>
              </div>
            ) : null,
          )}
          {Array.isArray(metrics.notes) &&
            metrics.notes.map((note) => (
              <p key={note} className="subtle">
                {note}
              </p>
            ))}
        </div>
      )}
      {projectRef && (
        <div className="outcome-form">
          <h4>登记本项目投标结果</h4>
          <Badge tone="neutral">未录入不推断中标/未中标</Badge>
          <select aria-label="投标结果" value={outcome} onChange={(event) => setOutcome(event.target.value)}>
            <option value="">选择结果</option>
            <option value="won">中标</option>
            <option value="lost">未中标</option>
            <option value="failed">流标/废标</option>
            <option value="cancelled">已取消/放弃</option>
          </select>
          <input
            aria-label="失标原因"
            placeholder="原因说明（可选）"
            value={reason}
            onChange={(event) => setReason(event.target.value)}
          />
          <Button size="sm" variant="primary" loading={busy} onClick={() => void handleSaveOutcome()}>
            保存结果
          </Button>
        </div>
      )}
    </section>
  )
}
