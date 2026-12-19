import { request, requestBlob } from '../lib/http'
import type { BidTemplate, BidTemplateVersion, TemplateMatch } from '../lib/types'

function templateBase(id: string): string {
  return `/projects/templates/center/${encodeURIComponent(id)}`
}

/** 浏览器端把模板文件读为 base64（后端 TemplateCreate/TemplateVersionCreate 需要 file_b64）。 */
export function readFileBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => {
      const text = typeof reader.result === 'string' ? reader.result : ''
      const comma = text.indexOf(',')
      resolve(comma >= 0 ? text.slice(comma + 1) : text)
    }
    reader.onerror = () => reject(reader.error || new Error('读取文件失败'))
    reader.readAsDataURL(file)
  })
}

export async function listPersonalTemplates(): Promise<BidTemplate[]> {
  const data = await request<unknown>('/projects/templates/personal')
  const items = Array.isArray(data)
    ? data
    : (data as { items?: unknown[] } | null)?.items
  return Array.isArray(items) ? (items as BidTemplate[]) : []
}

export async function listTemplateCenter(params: {
  scope?: string
  keyword?: string
  industry?: string
  category?: string
  limit?: number
} = {}): Promise<BidTemplate[]> {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && String(value).trim() !== '') {
      search.set(key, String(value))
    }
  }
  const query = search.toString()
  const data = await request<unknown>(`/projects/templates/center${query ? `?${query}` : ''}`)
  const items = Array.isArray(data)
    ? data
    : (data as { items?: unknown[] } | null)?.items
  return Array.isArray(items) ? (items as BidTemplate[]) : []
}

export function createTemplate(payload: {
  name: string
  filename: string
  file_b64: string
  scope?: 'personal' | 'enterprise' | 'platform'
  enterprise_id?: string | null
  meta?: Record<string, unknown> | null
  note?: string
}): Promise<BidTemplate> {
  return request<BidTemplate>('/projects/templates/center', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function getTemplate(templateId: string): Promise<BidTemplate> {
  return request<BidTemplate>(templateBase(templateId))
}

export function updateTemplate(
  templateId: string,
  payload: {
    name?: string
    meta?: Record<string, unknown>
    enabled?: boolean
    review_status?: string
    note?: string
  },
): Promise<BidTemplate> {
  return request<BidTemplate>(templateBase(templateId), {
    method: 'PATCH',
    body: JSON.stringify(payload),
  })
}

export function deleteTemplate(templateId: string): Promise<Record<string, unknown>> {
  return request<Record<string, unknown>>(templateBase(templateId), { method: 'DELETE' })
}

export async function listTemplateVersions(templateId: string): Promise<BidTemplateVersion[]> {
  const data = await request<unknown>(`${templateBase(templateId)}/versions`)
  const items = Array.isArray(data)
    ? data
    : (data as { versions?: unknown[]; items?: unknown[] } | null)?.versions ||
      (data as { items?: unknown[] } | null)?.items
  return Array.isArray(items) ? (items as BidTemplateVersion[]) : []
}

export function addTemplateVersion(
  templateId: string,
  payload: { filename: string; file_b64: string; note?: string },
): Promise<BidTemplateVersion> {
  return request<BidTemplateVersion>(`${templateBase(templateId)}/versions`, {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function compareTemplateVersions(
  templateId: string,
  fromVersion: string,
  toVersion: string,
): Promise<Record<string, unknown>> {
  const query = new URLSearchParams({ from: fromVersion, to: toVersion }).toString()
  return request<Record<string, unknown>>(`${templateBase(templateId)}/compare?${query}`)
}

export function instantiateTemplate(
  templateId: string,
  payload: { name?: string; include_boq?: boolean; include_images?: boolean } = {},
): Promise<Record<string, unknown>> {
  return request<Record<string, unknown>>(`${templateBase(templateId)}/instantiate`, {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export async function getProjectTemplateMatches(
  ref: string,
  limit = 20,
): Promise<{ matches: TemplateMatch[]; [key: string]: unknown }> {
  const data = await request<unknown>(
    `/projects/${encodeURIComponent(ref)}/template-matches?limit=${limit}`,
  )
  const record =
    data && typeof data === 'object' && !Array.isArray(data)
      ? (data as Record<string, unknown>)
      : {}
  const matches = Array.isArray(record.matches)
    ? (record.matches as TemplateMatch[])
    : Array.isArray(data)
      ? (data as TemplateMatch[])
      : []
  return { ...record, matches }
}

export function downloadTemplateVersion(templateId: string, version: number) {
  return requestBlob(
    `${templateBase(templateId)}/versions/${encodeURIComponent(String(version))}/download`,
    undefined,
    `template-v${version}.docx`,
  )
}
