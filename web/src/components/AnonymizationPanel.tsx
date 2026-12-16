import { useEffect, useRef, useState } from 'react'
import { FileCheck2, ShieldCheck, Upload } from 'lucide-react'
import {
  applyAnonymization,
  confirmAnonymization,
  exportAnonymizationReport,
  getAnonymizationJob,
  listAnonymizationJobs,
  uploadAnonymizationScan,
} from '../api/anonymization'
import { downloadBlob } from '../api/generation'
import { Badge } from './Badge'
import { Button } from './Button'
import { EmptyState } from './Feedback'
import { messageOf } from '../lib/http'
import { useToast } from '../context/useToast'
import type { AnonymizationFinding, AnonymizationJob } from '../lib/types'

const RISK_TONE: Record<string, 'danger' | 'warn' | 'info' | 'neutral'> = {
  high: 'danger',
  medium: 'warn',
  low: 'info',
}

const STATUS_LABEL: Record<string, string> = {
  queued: '排队中',
  scanning: '扫描中',
  scanned: '待确认',
  confirming: '确认中',
  applied: '已生成脱敏副本',
  failed: '失败',
  cancelled: '已取消',
}

function findingIdOf(finding: AnonymizationFinding): string {
  return String(finding.finding_id || finding.id || '')
}

/**
 * 暗标智能脱敏入口（v0.35.0 P0-01）：上传 DOCX → 扫描 → 人工确认 → 生成脱敏副本。
 * 原文件只读；未确认的高风险项绝不显示为已通过。
 */
export function AnonymizationPanel({
  projectRef,
  canWrite,
}: {
  projectRef: string
  canWrite: boolean
}) {
  const toast = useToast()
  const [jobs, setJobs] = useState<AnonymizationJob[]>([])
  const [current, setCurrent] = useState<AnonymizationJob | null>(null)
  const [loading, setLoading] = useState(false)
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState('')
  const fileRef = useRef<HTMLInputElement>(null)

  async function refresh(selectId?: string, silent = false) {
    setLoading(true)
    if (!silent) setError('')
    try {
      const list = await listAnonymizationJobs(projectRef)
      const arr = Array.isArray(list) ? list : []
      setJobs(arr)
      const wanted = selectId || current?.id || arr[0]?.id
      if (wanted) {
        setCurrent(await getAnonymizationJob(projectRef, wanted))
      } else {
        setCurrent(null)
      }
    } catch (err) {
      if (!silent) setError(messageOf(err))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void refresh(undefined, true)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectRef])

  async function handleUpload(file: File | undefined) {
    if (!file || !canWrite) return
    setBusy('scan')
    setError('')
    try {
      const job = await uploadAnonymizationScan(projectRef, file)
      setCurrent(job)
      toast.success('暗标扫描完成', `发现 ${job.findings?.length || 0} 项待处理`)
      await refresh(job.id)
    } catch (err) {
      setError(messageOf(err))
      toast.error('暗标扫描失败', messageOf(err))
    } finally {
      setBusy(null)
      if (fileRef.current) fileRef.current.value = ''
    }
  }

  async function handleVerdict(
    finding: AnonymizationFinding,
    verdict: 'confirmed' | 'kept' | 'rejected',
  ) {
    if (!current || !canWrite) return
    setBusy(findingIdOf(finding))
    try {
      const job = await confirmAnonymization(projectRef, current.id, [
        { id: findingIdOf(finding), verdict },
      ])
      setCurrent(job)
      toast.success('已记录人工确认')
    } catch (err) {
      toast.error('确认失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  async function handleApply() {
    if (!current || !canWrite) return
    setBusy('apply')
    try {
      const job = await applyAnonymization(projectRef, current.id)
      setCurrent(job)
      if (job.passed) toast.success('已生成脱敏副本并通过二次扫描')
      else toast.warning('已生成副本，但二次扫描仍有待处理项')
      await refresh(job.id)
    } catch (err) {
      toast.error('生成脱敏副本失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  async function handleDownload() {
    if (!current) return
    try {
      const { blob, filename } = await exportAnonymizationReport(projectRef, current.id)
      downloadBlob(blob, filename)
    } catch (err) {
      toast.error('下载报告失败', messageOf(err))
    }
  }

  const counts = current?.counts || {}
  const findings = current?.findings || []
  const pendingHigh = findings.filter(
    (item) => item.risk === 'high' && item.verdict !== 'confirmed' && item.verdict !== 'kept',
  ).length

  return (
    <section className="panel" aria-labelledby="anonymization-title">
      <div className="panel-head">
        <h3 id="anonymization-title">
          <ShieldCheck size={16} /> 暗标智能脱敏
        </h3>
        <div className="panel-actions">
          {canWrite && (
            <>
              <input
                ref={fileRef}
                type="file"
                accept=".docx"
                aria-label="上传待脱敏 DOCX"
                style={{ display: 'none' }}
                onChange={(event) => void handleUpload(event.target.files?.[0])}
              />
              <Button
                variant="primary"
                size="sm"
                icon={<Upload size={14} />}
                loading={busy === 'scan'}
                onClick={() => fileRef.current?.click()}
              >
                上传 DOCX 扫描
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
      {!current && !loading && (
        <EmptyState
          icon={ShieldCheck}
          title="尚未执行暗标扫描"
          description="上传最终 DOCX 后扫描企业名称、联系人、Logo、文档属性、批注与修订记录等身份信息；原文件不会被修改。"
        />
      )}
      {current && (
        <div className="anon-job">
          <div className="anon-summary">
            <Badge tone={current.passed ? 'success' : current.status === 'failed' ? 'danger' : 'warn'}>
              {STATUS_LABEL[current.status] || current.status}
            </Badge>
            <span className="subtle">{current.source_filename}</span>
            <span className="mono">发现 {Number(counts.found ?? findings.length)} 项</span>
            <span className="mono">自动 {Number(counts.auto ?? 0)} 项</span>
            <span className="mono">待确认 {Number(counts.pending ?? pendingHigh)} 项</span>
            {pendingHigh > 0 && (
              <Badge tone="danger">高风险未确认 {pendingHigh}</Badge>
            )}
            {current.unchecked?.length > 0 && (
              <Badge tone="warn">未检查 {current.unchecked.length} 项（不算通过）</Badge>
            )}
            {current.sanitized_sha256 && (
              <span className="subtle mono" title={current.sanitized_sha256}>
                脱敏件 SHA256 {current.sanitized_sha256.slice(0, 12)}…
              </span>
            )}
          </div>
          {findings.length > 0 && (
            <ul className="anon-findings">
              {findings.map((finding) => {
                const fid = findingIdOf(finding)
                return (
                  <li key={fid} className="anon-finding">
                    <div>
                      <Badge tone={RISK_TONE[finding.risk] || 'neutral'}>
                        {finding.risk === 'high' ? '高风险' : finding.risk || '一般'}
                      </Badge>
                      <strong>{finding.rule_label || finding.category || '敏感信息'}</strong>
                      <span className="subtle"> · {finding.location || '文档'}</span>
                      <div className="anon-matched">{finding.matched_text}</div>
                      <span className="subtle">
                        处理方式：{finding.action === 'delete' ? '删除' : finding.action === 'keep_flag' ? '保留并人工复核' : '替换为占位'}
                        {finding.placeholder ? ` → ${finding.placeholder}` : ''}
                        {' · '}状态：{finding.verdict || 'pending'}
                      </span>
                    </div>
                    {canWrite && finding.verdict === 'pending' && (
                      <div className="anon-actions">
                        <Button
                          size="sm"
                          variant="secondary"
                          loading={busy === fid}
                          onClick={() => void handleVerdict(finding, 'confirmed')}
                        >
                          确认处理
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          loading={busy === fid}
                          onClick={() => void handleVerdict(finding, 'kept')}
                        >
                          保留并标记复核
                        </Button>
                      </div>
                    )}
                  </li>
                )
              })}
            </ul>
          )}
          {current.residual?.length > 0 && (
            <div className="inline-error">
              二次扫描仍发现 {current.residual.length} 处残留，请复核后再交付。
            </div>
          )}
          {current.status === 'applied' && (
            <p className="subtle">
              <FileCheck2 size={14} /> 脱敏副本已生成（原文件 SHA256 保持不变：{current.source_sha256.slice(0, 12)}…）。
              {current.validation && Object.keys(current.validation).length > 0 ? ' 格式校验已记录。' : ''}
            </p>
          )}
          <div className="anon-footer">
            {canWrite && current.status === 'scanned' && (
              <Button
                variant="primary"
                size="sm"
                loading={busy === 'apply'}
                disabled={pendingHigh > 0}
                title={pendingHigh > 0 ? '仍有高风险项未人工确认，不能生成正式副本' : undefined}
                onClick={() => void handleApply()}
              >
                生成脱敏副本并二次扫描
              </Button>
            )}
            <Button size="sm" variant="ghost" onClick={() => void handleDownload()}>
              下载脱敏报告
            </Button>
          </div>
          {jobs.length > 1 && (
            <select
              aria-label="切换暗标任务"
              value={current.id}
              onChange={(event) => void refresh(event.target.value)}
            >
              {jobs.map((job) => (
                <option key={job.id} value={job.id}>
                  {job.source_filename} · {STATUS_LABEL[job.status] || job.status}
                </option>
              ))}
            </select>
          )}
        </div>
      )}
    </section>
  )
}
