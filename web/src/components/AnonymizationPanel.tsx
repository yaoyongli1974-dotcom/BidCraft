import { useEffect, useRef, useState } from 'react'
import { FileCheck2, ShieldCheck, Upload } from 'lucide-react'
import {
  applyAnonymization,
  cancelAnonymization,
  confirmAnonymization,
  exportAnonymizationReport,
  getAnonymizationJob,
  isAsyncAck,
  listAnonymizationJobs,
  replaceAnonymizationImage,
  reviewAnonymizationImage,
  uploadAnonymizationScan,
} from '../api/anonymization'
import { downloadBlob } from '../api/generation'
import { Badge } from './Badge'
import { Button } from './Button'
import { EmptyState } from './Feedback'
import { messageOf } from '../lib/http'
import { useToast } from '../context/useToast'
import type { AnonymizationFinding, AnonymizationImage, AnonymizationJob } from '../lib/types'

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
  const [notice, setNotice] = useState('')
  const fileRef = useRef<HTMLInputElement>(null)
  const imageRefs = useRef<Record<string, HTMLInputElement | null>>({})
  const pollTimer = useRef<number | null>(null)

  const running = current?.status === 'queued' || current?.status === 'scanning' || current?.status === 'applying'

  useEffect(() => {
    if (!running || !current?.id) return
    let cancelled = false
    const tick = async () => {
      try {
        const fresh = await getAnonymizationJob(projectRef, current.id)
        if (cancelled) return
        setCurrent(fresh)
        if (fresh.status !== 'queued' && fresh.status !== 'scanning' && fresh.status !== 'applying') {
          await refresh(fresh.id, true)
        }
      } catch {
        // 轮询失败保持当前状态，下次重试
      }
    }
    pollTimer.current = window.setInterval(() => void tick(), 1500)
    return () => {
      cancelled = true
      if (pollTimer.current) {
        window.clearInterval(pollTimer.current)
        pollTimer.current = null
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [running, current?.id, projectRef])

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
    setNotice('')
    try {
      const result = await uploadAnonymizationScan(projectRef, file)
      if (isAsyncAck(result)) {
        setNotice('大文件已进入后台扫描队列，页面会自动刷新进度（可关闭页面稍后回来查看）。')
        const queued = await getAnonymizationJob(projectRef, result.anonymization_job_id)
        setCurrent(queued)
        toast.success('已提交后台暗标扫描')
      } else {
        setCurrent(result)
        toast.success('暗标扫描完成', `发现 ${result.findings?.length || 0} 项待处理`)
        await refresh(result.id)
      }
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
    setNotice('')
    try {
      const result = await applyAnonymization(projectRef, current.id)
      if (isAsyncAck(result)) {
        setNotice('大文件脱敏已进入后台队列，完成后页面会自动刷新。')
        setCurrent(await getAnonymizationJob(projectRef, current.id))
        toast.success('已提交后台脱敏任务')
      } else {
        setCurrent(result)
        if (result.passed) toast.success('已生成脱敏副本并通过二次扫描')
        else toast.warning('已生成副本，但二次扫描仍有待处理项/未检查图片')
        await refresh(result.id)
      }
    } catch (err) {
      toast.error('生成脱敏副本失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  async function handleCancel() {
    if (!current || !canWrite) return
    setBusy('cancel')
    try {
      await cancelAnonymization(projectRef, current.id)
      toast.success('任务已取消')
      setCurrent(await getAnonymizationJob(projectRef, current.id))
    } catch (err) {
      toast.error('取消失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  async function handleReplaceImage(image: AnonymizationImage, file: File | undefined) {
    if (!current || !canWrite || !file) return
    const key = image.part || image.media || 'image'
    setBusy(`image:${key}`)
    try {
      const updated = await replaceAnonymizationImage(projectRef, current.id, file, {
        part: image.part,
      })
      setCurrent(updated)
      toast.success('替换图片已登记', '生成脱敏副本时将写入脱敏后的 DOCX')
    } catch (err) {
      toast.error('替换图片失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  async function handleReviewImage(
    image: AnonymizationImage,
    decision: 'reviewed_clean' | 'flagged',
  ) {
    if (!current || !canWrite) return
    const key = image.part || image.media || 'image'
    setBusy(`review:${key}`)
    try {
      const updated = await reviewAnonymizationImage(projectRef, current.id, {
        part: image.part,
        media: image.media,
        decision,
      })
      setCurrent(updated)
      toast.success(
        decision === 'reviewed_clean' ? '已确认图片无身份信息' : '已标记图片需替换，请上传替换图片',
      )
    } catch (err) {
      toast.error('图片复核失败', messageOf(err))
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
  const reviewStatusOf = (image: AnonymizationImage): string => {
    if (image.review_status) return image.review_status
    if (image.replacement_sha256) return image.replacement_recheck === 'failed' ? 'ocr_detected' : 'replaced'
    return image.has_findings ? 'ocr_detected' : 'pending_review'
  }
  const reviewPendingCount = (current?.images || []).filter(
    (image) => reviewStatusOf(image) === 'pending_review',
  ).length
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
            {reviewPendingCount > 0 && (
              <Badge tone="warn">待人工复核图片 {reviewPendingCount} 张（OCR 未命中≠安全）</Badge>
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
          {notice && <p className="subtle">{notice}</p>}
          {(current.images || []).length > 0 && (
            <div className="anon-images">
              <h4>
                图片检查（共 {current.images?.length} 张
                {typeof counts.images_unchecked === 'number'
                  ? `，未检查 ${counts.images_unchecked}`
                  : ''}
                {typeof counts.images_replaced === 'number'
                  ? `，已替换 ${counts.images_replaced}`
                  : ''}）
              </h4>
              <ul>
                {(current.images || []).map((image) => {
                  const key = image.part || image.media || 'image'
                  const replaced = Boolean(image.replacement_sha256)
                  const reviewStatus = reviewStatusOf(image)
                  const reviewedClean = reviewStatus === 'reviewed_clean'
                  const needsReplace =
                    image.has_findings ||
                    reviewStatus === 'ocr_detected' ||
                    image.ocr_status === 'failed' ||
                    image.ocr_status === 'unchecked'
                  const pendingReview = reviewStatus === 'pending_review' && !needsReplace
                  return (
                    <li key={key}>
                      <span className="mono">{image.media || image.part}</span>
                      <Badge
                        tone={
                          replaced || reviewedClean
                            ? 'success'
                            : pendingReview ||
                                image.ocr_status === 'failed' ||
                                image.ocr_status === 'unchecked'
                              ? 'warn'
                              : 'info'
                        }
                      >
                        {replaced
                          ? '已人工替换'
                          : reviewedClean
                            ? '人工复核：无身份信息'
                            : pendingReview
                              ? '待人工复核'
                              : image.ocr_status === 'failed'
                                ? 'OCR 失败（未检查）'
                                : image.ocr_status === 'unchecked'
                                  ? '未检查'
                                  : image.ocr_status === 'no_text'
                                    ? '已检查（无文字）'
                                    : image.ocr_status || '未检查'}
                      </Badge>
                      {image.ocr_text && <span className="subtle"> · {image.ocr_text.slice(0, 40)}</span>}
                      {replaced && (
                        <span className="subtle mono">
                          {' '}· 替换 SHA256 {image.replacement_sha256?.slice(0, 12)}…
                        </span>
                      )}
                      {canWrite && pendingReview && current.status !== 'applied' && (
                        <>
                          <Button
                            size="sm"
                            variant="ghost"
                            loading={busy === `review:${key}`}
                            onClick={() => void handleReviewImage(image, 'reviewed_clean')}
                          >
                            确认无身份信息
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            loading={busy === `review:${key}`}
                            onClick={() => void handleReviewImage(image, 'flagged')}
                          >
                            标记需替换
                          </Button>
                        </>
                      )}
                      {canWrite && needsReplace && current.status !== 'applied' && (
                        <>
                          <input
                            ref={(node) => {
                              imageRefs.current[key] = node
                            }}
                            type="file"
                            accept="image/png,image/jpeg,image/gif,image/bmp,image/webp"
                            aria-label={`上传替换图片 ${key}`}
                            style={{ display: 'none' }}
                            onChange={(event) => void handleReplaceImage(image, event.target.files?.[0])}
                          />
                          <Button
                            size="sm"
                            variant="ghost"
                            loading={busy === `image:${key}`}
                            onClick={() => imageRefs.current[key]?.click()}
                          >
                            上传替换图片
                          </Button>
                        </>
                      )}
                    </li>
                  )
                })}
              </ul>
            </div>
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
                disabled={
                  pendingHigh > 0 ||
                  (current.images || []).some(
                    (image) =>
                      (image.has_findings || reviewStatusOf(image) === 'ocr_detected') &&
                      !image.replacement_sha256 &&
                      image.ocr_status !== 'rejected',
                  )
                }
                title={
                  pendingHigh > 0
                    ? '仍有高风险项未人工确认，不能生成正式副本'
                    : (current.images || []).some(
                        (image) => image.has_findings && !image.replacement_sha256,
                      )
                      ? '图片内身份信息/Logo 必须先上传替换图片'
                      : undefined
                }
                onClick={() => void handleApply()}
              >
                生成脱敏副本并二次扫描
              </Button>
            )}
            {canWrite && running && (
              <Button
                size="sm"
                variant="ghost"
                loading={busy === 'cancel'}
                onClick={() => void handleCancel()}
              >
                取消任务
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
