import { useEffect, useRef, useState } from 'react'
import { LayoutTemplate, Upload } from 'lucide-react'
import {
  addTemplateVersion,
  createTemplate,
  deleteTemplate,
  instantiateTemplate,
  listTemplateCenter,
  readFileBase64,
  updateTemplate,
} from '../api/templateCenter'
import { Badge } from './Badge'
import { Button } from './Button'
import { EmptyState } from './Feedback'
import { messageOf } from '../lib/http'
import { useToast } from '../context/useToast'
import type { BidTemplate } from '../lib/types'

const REVIEW_LABEL: Record<string, string> = {
  draft: '草稿',
  pending: '待审核',
  review: '待审核',
  approved: '已审核',
  published: '已发布',
  rejected: '已驳回',
  archived: '已停用',
}

/**
 * 企业智能模板中心（v0.35.0 P1-02）：个人/企业模板列表、上传、审核发布与
 * 从模板创建项目；元数据与版本由后端校验。
 */
export function TemplateCenterPanel({
  enterpriseId,
  canWrite,
  onInstanced,
}: {
  enterpriseId?: string | null
  canWrite: boolean
  onInstanced?: (projectId: string) => void
}) {
  const toast = useToast()
  const [templates, setTemplates] = useState<BidTemplate[]>([])
  const [keyword, setKeyword] = useState('')
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState('')
  const [name, setName] = useState('')
  const [industry, setIndustry] = useState('')
  const fileRef = useRef<HTMLInputElement>(null)

  async function refresh() {
    try {
      setTemplates(await listTemplateCenter({ keyword, scope: enterpriseId ? 'enterprise' : '' }))
      setError('')
    } catch {
      // 初次加载失败保持空态，不打断宿主页面
    }
  }

  useEffect(() => {
    void refresh()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enterpriseId])

  async function handleUpload(file: File | undefined) {
    if (!file || !canWrite) return
    if (!name.trim()) {
      toast.error('请填写模板名称')
      return
    }
    setBusy('upload')
    try {
      const file_b64 = await readFileBase64(file)
      const meta: Record<string, unknown> = industry.trim() ? { industry: industry.trim() } : {}
      if (enterpriseId) {
        meta.enterprise_id = enterpriseId
      }
      await createTemplate({
        name: name.trim(),
        filename: file.name,
        file_b64,
        scope: enterpriseId ? 'enterprise' : 'personal',
        enterprise_id: enterpriseId || null,
        meta,
      })
      setName('')
      toast.success('模板已上传')
      await refresh()
    } catch (err) {
      toast.error('模板上传失败', messageOf(err))
    } finally {
      setBusy(null)
      if (fileRef.current) fileRef.current.value = ''
    }
  }

  async function handleVersion(template: BidTemplate, file: File | undefined) {
    if (!file || !canWrite) return
    setBusy(template.id)
    try {
      await addTemplateVersion(template.id, {
        filename: file.name,
        file_b64: await readFileBase64(file),
        note: '新版本上传',
      })
      toast.success('模板新版本已上传', '已有项目不受影响')
      await refresh()
    } catch (err) {
      toast.error('版本上传失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  async function handleReview(template: BidTemplate, review_status: string) {
    setBusy(template.id)
    try {
      await updateTemplate(template.id, { review_status, note: `状态流转：${review_status}` })
      toast.success(`模板已${REVIEW_LABEL[review_status] || review_status}`)
      await refresh()
    } catch (err) {
      toast.error('状态更新失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  async function handleInstantiate(template: BidTemplate) {
    setBusy(template.id)
    try {
      const project = await instantiateTemplate(template.id, {})
      toast.success('已从模板创建项目')
      const id = typeof project.id === 'string' ? project.id : ''
      if (id) onInstanced?.(id)
    } catch (err) {
      toast.error('从模板创建失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  async function handleDelete(template: BidTemplate) {
    setBusy(template.id)
    try {
      await deleteTemplate(template.id)
      toast.success('模板已删除')
      await refresh()
    } catch (err) {
      toast.error('删除失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  return (
    <section className="panel" aria-labelledby="template-center-title">
      <div className="panel-head">
        <h3 id="template-center-title">
          <LayoutTemplate size={16} /> 智能模板中心
        </h3>
        <div className="panel-actions">
          <input
            aria-label="搜索模板"
            placeholder="搜索模板名称/行业"
            value={keyword}
            onChange={(event) => setKeyword(event.target.value)}
          />
          <Button size="sm" variant="ghost" onClick={() => void refresh()}>
            搜索
          </Button>
        </div>
      </div>
      {error && (
        <div className="inline-error">
          {error}
        </div>
      )}
      {canWrite && (
        <div className="template-upload">
          <input
            aria-label="模板名称"
            placeholder="模板名称"
            value={name}
            onChange={(event) => setName(event.target.value)}
          />
          <input
            aria-label="行业类型"
            placeholder="行业类型（可选）"
            value={industry}
            onChange={(event) => setIndustry(event.target.value)}
          />
          <input
            ref={fileRef}
            type="file"
            accept=".docx"
            aria-label="上传模板 DOCX"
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
            上传模板
          </Button>
        </div>
      )}
      {templates.length === 0 ? (
        <EmptyState icon={LayoutTemplate} title="暂无模板" description="上传 DOCX 模板或由企业共享模板。" />
      ) : (
        <ul className="template-list">
          {templates.map((template) => (
            <li key={template.id} className="template-row">
              <div>
                <strong>{template.name}</strong>
                <Badge tone={template.review_status === 'published' ? 'success' : 'neutral'}>
                  {REVIEW_LABEL[template.review_status || ''] || template.review_status || '草稿'}
                </Badge>
                <span className="subtle">
                  {' '}
                  · {template.scope || 'personal'} · v{template.version || 1}
                  {template.industry ? ` · ${template.industry}` : ''}
                  {typeof template.use_count === 'number' ? ` · 使用 ${template.use_count} 次` : ''}
                </span>
              </div>
              {canWrite && (
                <div className="template-actions">
                  <input
                    type="file"
                    accept=".docx"
                    aria-label={`上传新版本 ${template.id}`}
                    style={{ display: 'none' }}
                    onChange={(event) => void handleVersion(template, event.target.files?.[0])}
                  />
                  {template.review_status !== 'published' && (
                    <Button
                      size="sm"
                      variant="secondary"
                      loading={busy === template.id}
                      onClick={() => void handleReview(template, 'publish')}
                    >
                      发布
                    </Button>
                  )}
                  <Button
                    size="sm"
                    variant="primary"
                    loading={busy === template.id}
                    onClick={() => void handleInstantiate(template)}
                  >
                    创建项目
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    loading={busy === template.id}
                    onClick={() => void handleReview(template, 'archive')}
                  >
                    停用
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    loading={busy === template.id}
                    onClick={() => void handleDelete(template)}
                  >
                    删除
                  </Button>
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
