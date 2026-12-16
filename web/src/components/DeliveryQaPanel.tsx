import { useEffect, useRef, useState } from 'react'
import { ClipboardCheck, Upload } from 'lucide-react'
import {
  checkDeliveryArtifact,
  getDeliveryCheck,
  getDeliveryStatus,
  listDeliveryChecks,
  uploadDeliveryCheck,
  waiveDeliveryCheck,
} from '../api/deliveryQuality'
import { Badge } from './Badge'
import { Button } from './Button'
import { EmptyState } from './Feedback'
import { messageOf } from '../lib/http'
import { useToast } from '../context/useToast'
import type { DeliveryQaCheck, DeliveryQaStatus } from '../lib/types'

const STATE_LABEL: Record<string, string> = {
  unchecked: '未质检',
  checking: '质检中',
  passed: '质检通过',
  needs_fix: '需要整改',
  blocked: '存在阻断问题',
  waived: '已人工豁免',
  not_required: '尚未登记交付件',
}

const STATE_TONE: Record<string, 'success' | 'warn' | 'danger' | 'info' | 'neutral'> = {
  passed: 'success',
  waived: 'info',
  needs_fix: 'warn',
  blocked: 'danger',
  checking: 'info',
  unchecked: 'neutral',
  not_required: 'neutral',
}

/**
 * 最终交付文件独立质检面板（v0.35.0 P0-02）：上传/引用实际交付文件，
 * 展示真实规则化 finding、状态机与人工豁免入口。
 */
export function DeliveryQaPanel({
  projectRef,
  canWrite,
  canWaive,
}: {
  projectRef: string
  canWrite: boolean
  canWaive?: boolean
}) {
  const toast = useToast()
  const [status, setStatus] = useState<DeliveryQaStatus | null>(null)
  const [checks, setChecks] = useState<DeliveryQaCheck[]>([])
  const [current, setCurrent] = useState<DeliveryQaCheck | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState('')
  const [waiveReason, setWaiveReason] = useState('')
  const fileRef = useRef<HTMLInputElement>(null)

  async function refresh(selectId?: string, silent = false) {
    if (!silent) setError('')
    try {
      const [nextStatus, list] = await Promise.all([
        getDeliveryStatus(projectRef),
        listDeliveryChecks(projectRef),
      ])
      setStatus(nextStatus)
      const arr = Array.isArray(list) ? list : []
      setChecks(arr)
      const wanted = selectId || current?.id || arr[0]?.id
      if (wanted) setCurrent(await getDeliveryCheck(projectRef, wanted))
      else setCurrent(null)
    } catch (err) {
      if (!silent) setError(messageOf(err))
    }
  }

  useEffect(() => {
    void refresh(undefined, true)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectRef])

  async function handleUpload(file: File | undefined) {
    if (!file || !canWrite) return
    setBusy('upload')
    try {
      const check = await uploadDeliveryCheck(projectRef, file)
      setCurrent(check)
      toast.success('交付文件质检完成', STATE_LABEL[check.state] || check.state)
      await refresh(check.id)
    } catch (err) {
      toast.error('交付质检失败', messageOf(err))
    } finally {
      setBusy(null)
      if (fileRef.current) fileRef.current.value = ''
    }
  }

  async function handleFromExport() {
    if (!canWrite) return
    setBusy('export')
    try {
      const result = await checkDeliveryArtifact(projectRef, { from_export: true })
      toast.success('已对最近导出文件发起质检')
      if ('id' in result && result.id) {
        setCurrent(result as DeliveryQaCheck)
        await refresh((result as DeliveryQaCheck).id)
      } else {
        await refresh()
      }
    } catch (err) {
      toast.error('质检最近导出文件失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  async function handleWaive() {
    if (!current || !canWaive) return
    const reason = waiveReason.trim()
    if (reason.length < 4) {
      toast.error('豁免失败', '豁免原因至少 4 个字')
      return
    }
    setBusy('waive')
    try {
      await waiveDeliveryCheck(projectRef, current.id, reason)
      setWaiveReason('')
      toast.success('已记录人工豁免', '豁免已写入完整审计并绑定当前文件指纹')
      await refresh(current.id)
    } catch (err) {
      toast.error('豁免失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  const state = status?.state || current?.state || 'not_required'
  const findings = current?.findings || []
  const stats = (current?.report?.summary as { stats?: Record<string, unknown> } | undefined)?.stats || {}

  return (
    <section className="panel" aria-labelledby="delivery-qa-title">
      <div className="panel-head">
        <h3 id="delivery-qa-title">
          <ClipboardCheck size={16} /> 最终交付文件独立质检
        </h3>
        <div className="panel-actions">
          <Badge tone={STATE_TONE[state] || 'neutral'}>{STATE_LABEL[state] || state}</Badge>
          {canWrite && (
            <>
              <input
                ref={fileRef}
                type="file"
                accept=".docx,.pdf"
                aria-label="上传最终交付文件"
                style={{ display: 'none' }}
                onChange={(event) => void handleUpload(event.target.files?.[0])}
              />
              <Button
                size="sm"
                variant="primary"
                icon={<Upload size={14} />}
                loading={busy === 'upload'}
                onClick={() => fileRef.current?.click()}
              >
                上传文件质检
              </Button>
              <Button
                size="sm"
                variant="secondary"
                loading={busy === 'export'}
                onClick={() => void handleFromExport()}
              >
                质检最近导出
              </Button>
            </>
          )}
        </div>
      </div>
      {error && (
        <div className="inline-error">
          {error}
        </div>
      )}
      {status?.stale && (
        <div className="inline-error">
          交付文件已变更，旧质检报告不再代表当前文件：{status.stale_reason || '请重新质检'}
        </div>
      )}
      {status?.engaged === false && (
        <p className="subtle">
          尚未登记最终交付文件；上传或「质检最近导出」后，导出将受交付质检门禁约束。
        </p>
      )}
      {current && (
        <div className="delivery-qa-detail">
          <p className="subtle">
            文件：{current.artifact?.filename || '—'} · SHA256{' '}
            <span className="mono">{current.artifact_sha256.slice(0, 12)}…</span>
            {Object.keys(stats).length > 0 && (
              <>
                {' · '}评分 {String(current.report?.overall_score ?? '—')} · 等级{' '}
                {String(current.report?.grade ?? '—')}
              </>
            )}
          </p>
          {current.waiver && (
            <p className="subtle">
              已豁免：{current.waiver.reason}（{current.waiver.waived_by}）
            </p>
          )}
          {findings.length === 0 ? (
            <EmptyState icon={ClipboardCheck} title="未发现交付文件问题" description="质检按真实文件字节流规则化执行。" />
          ) : (
            <ul className="delivery-qa-findings">
              {findings.map((finding) => (
                <li key={finding.id || finding.rule_id + finding.title}>
                  <div>
                    <Badge
                      tone={
                        finding.level === 'blocking' || finding.level === 'critical'
                          ? 'danger'
                          : finding.level === 'major'
                            ? 'warn'
                            : 'info'
                      }
                    >
                      {finding.level}
                    </Badge>
                    <strong>{finding.title}</strong>
                    <span className="subtle mono"> · {finding.rule_id}</span>
                    {finding.page ? <span className="subtle"> · 第 {finding.page} 页</span> : null}
                    {finding.location ? <span className="subtle"> · {finding.location}</span> : null}
                    {finding.needs_manual && <Badge tone="warn">需人工确认</Badge>}
                    <p>{finding.description}</p>
                    {finding.evidence_quote && (
                      <blockquote className="delivery-qa-evidence">{finding.evidence_quote}</blockquote>
                    )}
                    <p className="subtle">整改建议：{finding.recommendation}</p>
                  </div>
                </li>
              ))}
            </ul>
          )}
          {canWaive && (current.state === 'needs_fix' || current.state === 'blocked') && (
            <div className="delivery-qa-waive">
              <label>
                豁免原因（项目负责人操作，写入审计）
                <textarea
                  rows={2}
                  value={waiveReason}
                  onChange={(event) => setWaiveReason(event.target.value)}
                  aria-label="交付质检豁免原因"
                />
              </label>
              <Button
                size="sm"
                variant="danger"
                loading={busy === 'waive'}
                onClick={() => void handleWaive()}
              >
                人工豁免
              </Button>
            </div>
          )}
          {checks.length > 1 && (
            <select
              aria-label="切换交付质检记录"
              value={current.id}
              onChange={(event) => void refresh(event.target.value)}
            >
              {checks.map((check) => (
                <option key={check.id} value={check.id}>
                  {check.artifact?.filename || check.id} · {STATE_LABEL[check.state] || check.state}
                </option>
              ))}
            </select>
          )}
        </div>
      )}
    </section>
  )
}
