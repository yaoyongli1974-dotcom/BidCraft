import { useEffect, useRef, useState } from 'react'
import { Wrench } from 'lucide-react'
import {
  assignQualityFinding,
  findingEvidenceUrl,
  getLatestEvaluation,
  updateQualityFinding,
  uploadFindingEvidence,
} from '../api/evaluation'
import { Badge } from './Badge'
import { Button } from './Button'
import { EmptyState } from './Feedback'
import { messageOf } from '../lib/http'
import { useToast } from '../context/useToast'
import type { QualityFinding } from '../lib/types'

/**
 * 质量问题整改闭环（v0.35.0 P0-03）：指派负责人/期限、上传整改证据、
 * 处置关闭与重新打开，保留 append-only 历史。
 */
export function FindingRemediationPanel({
  projectRef,
  canWrite,
}: {
  projectRef: string
  canWrite: boolean
}) {
  const toast = useToast()
  const [findings, setFindings] = useState<QualityFinding[]>([])
  const [assignee, setAssignee] = useState<Record<string, string>>({})
  const [dueAt, setDueAt] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState('')
  const uploadRefs = useRef<Record<string, HTMLInputElement | null>>({})

  async function refresh() {
    try {
      const report = await getLatestEvaluation(projectRef)
      setFindings(report?.findings || [])
      setError('')
    } catch {
      // 初次加载失败保持空态，不打断宿主页面
    }
  }

  useEffect(() => {
    void refresh()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectRef])

  async function handleAssign(finding: QualityFinding) {
    const who = (assignee[finding.id] || '').trim()
    if (!who) {
      toast.error('指派失败', '请填写负责人用户名')
      return
    }
    setBusy(finding.id)
    try {
      const updated = await assignQualityFinding(projectRef, finding.id, {
        assignee: who,
        due_at: dueAt[finding.id] || null,
      })
      setFindings((rows) => rows.map((row) => (row.id === finding.id ? updated : row)))
      toast.success('已指派整改负责人')
    } catch (err) {
      toast.error('指派失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  async function handleStatus(finding: QualityFinding, status: 'handled' | 'open') {
    setBusy(finding.id)
    try {
      const updated = await updateQualityFinding(projectRef, finding.id, {
        status,
        note: status === 'handled' ? '整改完成' : '复核后重新打开',
      })
      setFindings((rows) => rows.map((row) => (row.id === finding.id ? updated : row)))
      toast.success(status === 'handled' ? '已标记整改完成' : '已重新打开')
    } catch (err) {
      toast.error('更新失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  async function handleEvidence(finding: QualityFinding, file: File | undefined) {
    if (!file) return
    setBusy(finding.id)
    try {
      const updated = await uploadFindingEvidence(projectRef, finding.id, file)
      setFindings((rows) => rows.map((row) => (row.id === finding.id ? updated : row)))
      toast.success('整改证据已上传')
    } catch (err) {
      toast.error('上传证据失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  return (
    <section className="panel" aria-labelledby="finding-remediation-title">
      <div className="panel-head">
        <h3 id="finding-remediation-title">
          <Wrench size={16} /> 问题整改闭环
        </h3>
      </div>
      {error && (
        <div className="inline-error">
          {error}
        </div>
      )}
      {findings.length === 0 ? (
        <EmptyState icon={Wrench} title="暂无可整改的问题" description="最新质量报告没有 finding。" />
      ) : (
        <ul className="remediation-list">
          {findings.map((finding) => (
            <li key={finding.id} className="remediation-row">
              <div>
                <Badge tone={finding.level === 'blocking' ? 'danger' : 'warn'}>
                  {finding.level}
                </Badge>
                <strong>整改：{finding.title}</strong>
                <span className="subtle"> · {finding.status}</span>
                {finding.overdue && <Badge tone="danger">已逾期</Badge>}
                {finding.assignee_name && (
                  <span className="subtle"> · 负责人 {finding.assignee_name}</span>
                )}
                {finding.due_at && <span className="subtle"> · 期限 {finding.due_at.slice(0, 10)}</span>}
                {(finding.evidence_files || []).length > 0 && (
                  <ul className="remediation-evidence">
                    {(finding.evidence_files || []).map((file) => (
                      <li key={file.stored_name}>
                        <a
                          href={findingEvidenceUrl(projectRef, finding.id, file.stored_name)}
                          target="_blank"
                          rel="noreferrer"
                        >
                          {file.filename}
                        </a>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
              {canWrite && (
                <div className="remediation-actions">
                  <input
                    aria-label={`指派负责人 ${finding.id}`}
                    placeholder="负责人用户名"
                    value={assignee[finding.id] || ''}
                    onChange={(event) =>
                      setAssignee((prev) => ({ ...prev, [finding.id]: event.target.value }))
                    }
                  />
                  <input
                    type="date"
                    aria-label={`整改期限 ${finding.id}`}
                    value={dueAt[finding.id] || ''}
                    onChange={(event) =>
                      setDueAt((prev) => ({ ...prev, [finding.id]: event.target.value }))
                    }
                  />
                  <Button
                    size="sm"
                    loading={busy === finding.id}
                    onClick={() => void handleAssign(finding)}
                  >
                    指派
                  </Button>
                  <input
                    ref={(node) => {
                      uploadRefs.current[finding.id] = node
                    }}
                    type="file"
                    aria-label={`上传整改证据 ${finding.id}`}
                    style={{ display: 'none' }}
                    onChange={(event) => void handleEvidence(finding, event.target.files?.[0])}
                  />
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => uploadRefs.current[finding.id]?.click()}
                  >
                    上传证据
                  </Button>
                  {finding.status === 'open' ? (
                    <Button
                      size="sm"
                      variant="primary"
                      onClick={() => void handleStatus(finding, 'handled')}
                    >
                      标记完成
                    </Button>
                  ) : (
                    <Button
                      size="sm"
                      variant="secondary"
                      onClick={() => void handleStatus(finding, 'open')}
                    >
                      重新打开
                    </Button>
                  )}
                </div>
              )}
              {(finding.history || []).length > 0 && (
                <details>
                  <summary className="subtle">整改历史（{finding.history?.length}）</summary>
                  <ul>
                    {(finding.history || []).map((entry, index) => (
                      <li key={index} className="subtle">
                        {entry.at} · {entry.by} · {entry.action}
                        {entry.from || entry.to ? ` ${entry.from || ''} → ${entry.to || ''}` : ''}
                        {entry.note ? `：${entry.note}` : ''}
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
