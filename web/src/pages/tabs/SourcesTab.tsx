import { useRef, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import {
  AlertCircle,
  CheckCircle2,
  Download,
  FileSpreadsheet,
  FileText,
  Info,
  LockKeyhole,
  RefreshCw,
  Trash2,
  UploadCloud,
  X,
} from 'lucide-react'
import { useWorkspace } from '../useWorkspace'
import { deleteSource, parseProject, sourceFileUrl, uploadSource } from '../../api/project'
import type { ParsePolicy } from '../../api/project'
import { ApiError } from '../../lib/http'
import { messageOf } from '../../lib/http'
import type { SourceFile } from '../../lib/types'
import {
  className,
  formatDate,
  formatFileSize,
  formatRelative,
  parseState,
} from '../../lib/format'
import { Badge } from '../../components/Badge'
import { Button } from '../../components/Button'
import { EmptyState, ProgressBar } from '../../components/Feedback'
import { GateBanner, TabHeading } from '../../components/Workbench'
import { useToast } from '../../context/useToast'
import { useConfirm } from '../../context/useConfirm'
import { useHealth } from '../../context/useHealth'

const ACCEPT = '.pdf,.docx,.txt,.xlsx,.xlsm'
const EXTENSIONS = ['pdf', 'docx', 'txt', 'xlsx', 'xlsm']

const ROLE_LABEL: Record<string, string> = {
  tender: '招标文件',
  annex: '附件',
  clarification: '澄清文件',
  other: '其他文件',
}

interface ParseFeedback {
  notes: string[]
  missing: string[]
}

export function SourcesTab() {
  const {
    ref,
    basePath,
    project,
    sources,
    sourcesLoading,
    reloadProject,
    reloadSources,
    canWrite,
  } = useWorkspace()
  const toast = useToast()
  const confirm = useConfirm()
  const { health } = useHealth()
  const navigate = useNavigate()
  const location = useLocation()
  const inputRef = useRef<HTMLInputElement>(null)
  const [dragActive, setDragActive] = useState(false)
  const [uploading, setUploading] = useState<{ name: string; percent: number } | null>(null)
  const [parsing, setParsing] = useState(false)
  const [deleting, setDeleting] = useState<string | null>(null)
  const [feedback, setFeedback] = useState<ParseFeedback | null>(null)
  const [justCreated, setJustCreated] = useState(
    Boolean((location.state as { justCreated?: boolean } | null)?.justCreated),
  )

  // 不新增字段：最早的招标文件即为当前准本，供用户判断该删哪一份。
  const ruleParseReason = !health
    ? ''
    : health.parse_llm === false
      ? '大模型解析已关闭'
      : health.offline
        ? '当前处于离线模式，无法调用大模型'
        : !health.model_configured
          ? '当前未配置可用的大模型'
          : ''

  const confirmRuleParseBefore = async (action: string): Promise<boolean> => {
    if (!ruleParseReason) return true
    return confirm({
      title: '当前无法使用大模型解析',
      description: `${ruleParseReason}。继续后${action}将仅使用规则解析，可能遗漏招标文件原文中已明确写出的内容，导致事实台账缺失。`,
      note: '建议先在后台配置可用的对话模型；如确认继续，请人工核对解析结果。',
      confirmLabel: '确认并继续',
      cancelLabel: '取消',
      tone: 'warning',
    })
  }

  const confirmRuleFallback = async (reason = ''): Promise<boolean> =>
    confirm({
      title: '本次解析未使用大模型',
      description: `${reason || '大模型解析未通过验收或不可用'}。继续后将仅使用规则解析，可能遗漏原文中已明确写出的内容，事实台账可能不完整。`,
      note: '本次操作尚未写入正式台账；点击「确认并继续」后将按规则解析重试，建议配置大模型后重新解析。',
      confirmLabel: '确认并继续',
      cancelLabel: '取消',
      tone: 'warning',
    })

  /** 按用户事前确认的策略执行：已允许规则回退时直接执行，不重复确认或先发 require_llm。 */
  const runWithPolicy = async <T,>(
    run: (policy: ParsePolicy) => Promise<T>,
    policy: ParsePolicy,
  ): Promise<T | null> => {
    if (policy === 'allow_rules_fallback' || policy === 'compat') return run(policy)
    return runWithFallbackPolicy(run)
  }

  /** require_llm 策略失败时后端 409 且不写入业务状态，先询问用户是否允许规则回退再重试。 */
  const runWithFallbackPolicy = async <T,>(run: (policy: ParsePolicy) => Promise<T>): Promise<T | null> => {
    try {
      return await run('require_llm')
    } catch (error) {
      const detail = error instanceof ApiError ? error.detail : null
      const isLlmRequired =
        error instanceof ApiError &&
        error.status === 409 &&
        Boolean(
          (detail && typeof detail === 'object' && (detail as { code?: string }).code === 'LLM_REQUIRED_FAILED') ||
      (typeof detail === 'string' && detail.includes('LLM_REQUIRED_FAILED')) ||
          (error.payload && typeof error.payload === 'object' &&
            (error.payload as { detail?: { code?: string } }).detail?.code === 'LLM_REQUIRED_FAILED'),
        )
      if (!isLlmRequired) throw error
      const reason =
        detail && typeof detail === 'object' && 'message' in detail
          ? String((detail as { message?: unknown }).message || '')
          : ''
      if (!(await confirmRuleFallback(reason))) return null
      return run('allow_rules_fallback')
    }
  }

  const primaryId = sources
    .filter((source) => source.role === 'tender')
    .map((source) => ({ id: source.id, created: source.created_at || '' }))
    .sort((a, b) => a.created.localeCompare(b.created))[0]?.id

  const openPicker = () => {
    if (!canWrite || uploading) return
    inputRef.current?.click()
  }

  const handleFiles = async (files: File[]) => {
    if (!canWrite) return
    const valid = files.filter((file) => {
      const extension = file.name.split('.').pop()?.toLowerCase() || ''
      return EXTENSIONS.includes(extension)
    })
    const rejected = files.length - valid.length
    if (rejected > 0) {
      toast.warning(
        '部分文件未加入',
        `仅支持 ${EXTENSIONS.join('、').toUpperCase()}。已跳过 ${rejected} 个文件。`,
      )
    }
    if (!valid.length) return
    // 无模型/离线/关闭解析：在上传前明确确认并传入 allow_rules_fallback；
    // 有模型：先以 require_llm 执行，失败且无任何写入时再确认后重试规则回退。
    const preflightPolicy: ParsePolicy = ruleParseReason ? 'allow_rules_fallback' : 'require_llm'
    if (!(await confirmRuleParseBefore('本次上传解析'))) return

    const collectedNotes: string[] = []
    const collectedWarnings: string[] = []
    let lastMissing: string[] = []
    for (const file of valid) {
      setUploading({ name: file.name, percent: 0 })
      try {
        const result = await runWithPolicy(
          (policy) =>
            uploadSource(ref, file, (percent) => setUploading({ name: file.name, percent }), policy),
          preflightPolicy,
        )
        if (!result) {
          setUploading(null)
          return
        }
        collectedNotes.push(...(result.notes || []))
        collectedWarnings.push(...(result.identity_warnings || []))
        lastMissing = result.missing_required || []
      } catch (error) {
        toast.error(`「${file.name}」上传失败`, messageOf(error))
      }
    }
    setUploading(null)
    setFeedback({ notes: collectedNotes, missing: lastMissing })
    try {
      await Promise.all([reloadProject(), reloadSources()])
    } catch (error) {
      toast.warning('文件已上传，但刷新项目状态失败', messageOf(error))
    }
    if (collectedNotes.length === 0 && lastMissing.length === 0) {
      toast.success('导入完成', '招标文件已解析，事实台账已更新。')
    } else if (lastMissing.length > 0) {
      toast.warning(
        '解析完成，但仍有缺失',
        `还缺 ${lastMissing.length} 项必填事实，补齐后才能生成正文。`,
      )
    } else {
      toast.success('解析完成', '请查看下方解析提示，并校订事实台账。')
    }
    if (collectedWarnings.length > 0) {
      toast.warning('可能传错了招标文件', collectedWarnings.join(' '))
    }
  }

  const reparse = async () => {
    if (!canWrite) return
    const accepted = await confirm({
      title: '重新解析全部招标文件？',
      description:
        '系统会重新抽取事实、材料、参数与评分条目。人工校订过的事实可能被新的解析结果覆盖。',
      note: '如果只是个别字段有误，建议直接在「事实台账」中修改，不必重新解析。',
      confirmLabel: '重新解析',
      tone: 'warning',
    })
    if (!accepted) return
    if (!(await confirmRuleParseBefore('本次重新解析'))) return
    const preflightPolicy: ParsePolicy = ruleParseReason ? 'allow_rules_fallback' : 'require_llm'
    setParsing(true)
    setFeedback(null)
    try {
      const result = await runWithPolicy((policy) => parseProject(ref, policy), preflightPolicy)
      if (!result) return
      setFeedback({
        notes: result.notes || [],
        missing: result.missing_required || [],
      })
      await Promise.all([reloadProject(), reloadSources()])
      toast.success('重新解析完成', '事实台账与项目统计已刷新。')
    } catch (error) {
      toast.error('重新解析失败', messageOf(error))
    } finally {
      setParsing(false)
    }
  }

  const handleDelete = async (source: SourceFile) => {
    if (!canWrite) return
    const accepted = await confirm({
      title: '删除这份招标文件？',
      description: `将移除「${source.filename}」，并用剩余招标文件重新抽取事实、重建台账。`,
      note: '人工确认或手动填写的事实不会被自动覆盖；删除后原件不可恢复。',
      confirmLabel: '删除并重建',
      tone: 'danger',
    })
    if (!accepted) return
    const willReparse = sources.some((item) => item.id !== source.id)
    if (willReparse && !(await confirmRuleParseBefore('删除后的台账重建'))) return
    const preflightPolicy: ParsePolicy = ruleParseReason ? 'allow_rules_fallback' : 'require_llm'
    setDeleting(source.id)
    try {
      const result = await runWithPolicy(
        (policy) => deleteSource(ref, source.id, policy),
        preflightPolicy,
      )
      if (!result) {
        await Promise.all([reloadProject(), reloadSources()])
        return
      }
      await Promise.all([reloadProject(), reloadSources()])
      toast.success('已删除并重建台账', `已移除「${source.filename}」。`)
    } catch (error) {
      toast.error('删除招标文件失败', messageOf(error))
    } finally {
      setDeleting(null)
    }
  }

  const goToMissing = () => {
    navigate(`${basePath}/ledger`, {
      state: { highlight: feedback?.missing || project.missing_required || [] },
    })
  }

  return (
    <div className="tab-content sources-tab">
      <TabHeading
        eyebrow="招标文件"
        title="导入与解析"
        description="支持 PDF、DOCX、TXT、XLSX。文件仅在本机解析，解析结果会进入事实台账。"
        actions={
          <Button
            variant="secondary"
            icon={<RefreshCw size={15} className={parsing ? 'spin' : undefined} />}
            onClick={reparse}
            loading={parsing}
            disabled={!canWrite || sources.length === 0 || Boolean(uploading)}
            title={!canWrite ? '只读成员不能重新解析' : undefined}
          >
            重新解析
          </Button>
        }
      />

      {justCreated && (
        <div className="notice notice--info">
          <Info size={17} />
          <div>
            <strong>项目已创建</strong>
            <p>先导入招标文件。解析完成后，必填事实会自动进入台账。</p>
          </div>
          <button
            type="button"
            className="notice-close"
            onClick={() => setJustCreated(false)}
            aria-label="关闭提示"
          >
            <X size={14} />
          </button>
        </div>
      )}

      {feedback && feedback.missing.length > 0 && (
        <GateBanner
          count={feedback.missing.length}
          keys={feedback.missing}
          onLocate={goToMissing}
        />
      )}

      {feedback && feedback.notes.length > 0 && (
        <section className="parse-notes" aria-label="解析提示">
          <div className="parse-notes-head">
            <AlertCircle size={16} />
            <strong>解析提示</strong>
            <button
              type="button"
              className="text-btn"
              onClick={() => setFeedback({ ...feedback, notes: [] })}
            >
              收起
            </button>
          </div>
          <ul>
            {feedback.notes.map((note, index) => (
              <li key={index}>{note}</li>
            ))}
          </ul>
        </section>
      )}

      <div className="sources-layout">
        <section className="upload-column">
          <div
            className={className(
              'dropzone',
              !canWrite && 'is-readonly',
              dragActive && 'is-dragging',
              uploading && 'is-uploading',
            )}
            role={canWrite ? 'button' : 'group'}
            tabIndex={canWrite ? 0 : undefined}
            aria-label={canWrite ? '上传招标文件' : '只读成员不能上传文件'}
            aria-disabled={!canWrite}
            onClick={canWrite ? openPicker : undefined}
            onKeyDown={
              canWrite
                ? (event) => {
                    if (event.key === 'Enter' || event.key === ' ') {
                      event.preventDefault()
                      openPicker()
                    }
                  }
                : undefined
            }
            onDragOver={
              canWrite
                ? (event) => {
                    event.preventDefault()
                    if (!uploading) setDragActive(true)
                  }
                : undefined
            }
            onDragLeave={
              canWrite
                ? (event) => {
                    if (event.currentTarget.contains(event.relatedTarget as Node)) return
                    setDragActive(false)
                  }
                : undefined
            }
            onDrop={
              canWrite
                ? (event) => {
                    event.preventDefault()
                    setDragActive(false)
                    if (uploading) return
                    void handleFiles(Array.from(event.dataTransfer.files))
                  }
                : undefined
            }
          >
            {canWrite && (
              <input
                ref={inputRef}
                type="file"
                accept={ACCEPT}
                multiple
                className="sr-only"
                onChange={(event) => {
                  const files = Array.from(event.target.files || [])
                  event.target.value = ''
                  void handleFiles(files)
                }}
              />
            )}
            {!canWrite ? (
              <>
                <div className="dropzone-icon" aria-hidden>
                  <LockKeyhole size={28} strokeWidth={1.5} />
                </div>
                <strong>只读成员不能上传文件</strong>
                <p>可以查看已导入文件、解析状态，并下载原件。</p>
                <p className="dropzone-hint">
                  如需补充或重新解析招标文件，请联系投标经理或超级管理员。
                </p>
              </>
            ) : uploading ? (
              <div className="upload-progress-state">
                <div className="upload-spinner">
                  <RefreshCw size={22} className="spin" />
                </div>
                <strong>正在上传并解析</strong>
                <p className="upload-filename" title={uploading.name}>
                  {uploading.name}
                </p>
                <div className="upload-meter">
                  <ProgressBar value={uploading.percent} tone="accent" />
                  <span className="mono">{uploading.percent}%</span>
                </div>
                <p className="dropzone-hint">解析耗时取决于文件页数与表格数量，请保持页面打开。</p>
              </div>
            ) : (
              <>
                <div className="dropzone-icon" aria-hidden>
                  <UploadCloud size={30} strokeWidth={1.5} />
                </div>
                <strong>拖拽招标文件到这里</strong>
                <p>或点击选择文件，可一次选择多份</p>
                <span className="dropzone-formats mono">PDF · DOCX · TXT · XLSX</span>
                <p className="dropzone-hint">
                  文件不会上传到外部服务。扫描版 PDF 需先 OCR，否则无法抽取文字。
                </p>
              </>
            )}
          </div>

          <div className="side-note">
            <div className="side-note-head">
              <Info size={15} />
              <strong>关于扫描件</strong>
            </div>
            <p>
              BidCraft 只解析 PDF 中的文本层。纯图片扫描件会得到空台账，请先用 OCR
              工具生成可搜索 PDF，再导入。
            </p>
          </div>

          <div className="side-note side-note--quiet">
            <div className="side-note-head">
              <CheckCircle2 size={15} />
              <strong>解析会做什么</strong>
            </div>
            <ul className="plain-list">
              <li>抽取项目、商务、资格与技术事实</li>
              <li>识别材料清单、技术参数、评分办法</li>
              <li>标记实质性要求与废标风险条款</li>
              <li>保留原文与页码，供人工核对</li>
            </ul>
          </div>
        </section>

        <section className="panel sources-panel">
          <div className="panel-head">
            <div>
              <div className="eyebrow">源文件</div>
              <h3>源文件</h3>
            </div>
            <span className="subtle">{sources.length} 份</span>
          </div>

          {sourcesLoading ? (
            <div className="source-list-loading" aria-busy="true">
              {Array.from({ length: 3 }).map((_, index) => (
                <div key={index} className="source-row source-row--skeleton">
                  <span className="skeleton" style={{ width: 36, height: 36, borderRadius: 8 }} />
                  <div>
                    <span className="skeleton" style={{ width: 200, height: 14 }} />
                    <span className="skeleton" style={{ width: 120, height: 10 }} />
                  </div>
                  <span className="skeleton" style={{ width: 60, height: 20 }} />
                </div>
              ))}
            </div>
          ) : sources.length === 0 ? (
            <EmptyState
              icon={FileText}
              title="还没有招标文件"
              description="从左侧拖入文件，或点击上传。传错了可以在文件列表中删除，随后会自动重建台账。"
              actions={
                <Button variant="primary" size="sm" onClick={openPicker}>
                  选择文件
                </Button>
              }
            />
          ) : (
            <div className="source-list">
              {sources.map((source) => (
                <SourceRow
                  key={source.id}
                  refId={ref}
                  source={source}
                  primary={source.id === primaryId}
                  canWrite={canWrite}
                  deleting={deleting === source.id}
                  onDelete={handleDelete}
                />
              ))}
            </div>
          )}

          <div className="source-table-foot">
            <span>解析结果可在「事实台账」中逐项校订。</span>
            <span className="mono">原件可下载 · 误传可删除重建</span>
          </div>
        </section>
      </div>
    </div>
  )
}

interface SourceRowProps {
  refId: string
  source: SourceFile
  primary: boolean
  canWrite: boolean
  deleting: boolean
  onDelete: (source: SourceFile) => void
}

function SourceRow({ refId, source, primary, canWrite, deleting, onDelete }: SourceRowProps) {
  const meta = parseState(source.parse_state)
  const extension = source.filename.split('.').pop()?.toLowerCase()
  const Icon = extension === 'xlsx' || extension === 'xlsm' ? FileSpreadsheet : FileText
  const role = source.role ? ROLE_LABEL[source.role] || source.role : '招标文件'
  return (
    <div className="source-row">
      <span className="source-type" aria-hidden>
        <Icon size={18} />
      </span>
      <div className="source-main">
        <div className="source-title-line">
          <span className="source-name" title={source.filename}>
            {source.filename}
          </span>
          <Badge tone={meta.tone} subtle>
            {meta.label}
          </Badge>
          <span className="source-role">{role}</span>
          {primary && (
            <Badge tone="accent" subtle>
              当前准本
            </Badge>
          )}
        </div>
        <div className="source-meta">
          <span>{source.page_count ? `${source.page_count} 页` : '页数未知'}</span>
          <span>{formatFileSize(source.size)}</span>
          <span>导入于 {formatDate(source.created_at, false)}</span>
          {formatRelative(source.created_at) !== formatDate(source.created_at, false) && (
            <span className="subtle" title={formatDate(source.created_at)}>
              {formatRelative(source.created_at)}
            </span>
          )}
        </div>
        {source.parse_note && (
          <div className="source-note">
            <AlertCircle size={13} />
            <span>{source.parse_note}</span>
          </div>
        )}
      </div>
      <div className="source-side">
        <a
          className="source-download"
          href={sourceFileUrl(refId, source.id)}
          download={source.filename}
          title={`下载原件 ${source.filename}`}
        >
          <Download size={13} />
          下载原件
        </a>
        {canWrite && (
          <button
            type="button"
            className="source-delete"
            onClick={() => onDelete(source)}
            disabled={deleting}
            title={deleting ? '正在删除并重建台账…' : '删除这份招标文件并重建台账'}
          >
            <Trash2 size={13} />
            {deleting ? '处理中…' : '删除并重建'}
          </button>
        )}
        {source.parse_state === 'failed' ? (
          <Badge tone="danger" subtle>
            需处理
          </Badge>
        ) : source.parse_state === 'parsed' ? (
          <CheckCircle2 size={17} className="success-icon" aria-label="解析成功" />
        ) : (
          <span className="subtle">—</span>
        )}
      </div>
    </div>
  )
}
