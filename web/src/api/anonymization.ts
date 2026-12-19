import { request, requestBlob, uploadForm } from '../lib/http'
import type { AnonymizationJob } from '../lib/types'

/** 异步扫描/脱敏：后端返回 202 与队列 Job 指针（无 findings）。 */
export interface AnonymizationAsyncAck {
  job_id: string
  anonymization_job_id: string
  status: string
  phase: 'scan' | 'apply'
}

export type AnonymizationScanResponse = AnonymizationJob | AnonymizationAsyncAck

function base(ref: string): string {
  return `/projects/${encodeURIComponent(ref)}/anonymization`
}

export async function uploadAnonymizationScan(
  ref: string,
  file: File,
  options: { async?: boolean } = {},
): Promise<AnonymizationScanResponse> {
  const form = new FormData()
  form.append('file', file)
  const query = options.async ? '?async=true' : ''
  return uploadForm<AnonymizationScanResponse>(`${base(ref)}/scan${query}`, form)
}

export function scanAnonymizationRef(
  ref: string,
  input: { source_file_id?: string; delivery_id?: string },
): Promise<AnonymizationJob> {
  return request<AnonymizationJob>(`${base(ref)}/scan-ref`, {
    method: 'POST',
    body: JSON.stringify(input),
  })
}

export function listAnonymizationJobs(ref: string, limit = 20): Promise<AnonymizationJob[]> {
  return request<AnonymizationJob[]>(`${base(ref)}?limit=${limit}`)
}

export function getAnonymizationJob(ref: string, jobId: string): Promise<AnonymizationJob> {
  return request<AnonymizationJob>(`${base(ref)}/${encodeURIComponent(jobId)}`)
}

export function confirmAnonymization(
  ref: string,
  jobId: string,
  verdicts: Array<{
    id: string
    verdict: 'pending' | 'confirmed' | 'rejected' | 'kept'
    action?: 'replace' | 'delete' | 'keep_flag'
    note?: string
  }>,
): Promise<AnonymizationJob> {
  return request<AnonymizationJob>(`${base(ref)}/${encodeURIComponent(jobId)}/confirm`, {
    method: 'POST',
    body: JSON.stringify({ verdicts }),
  })
}

export function applyAnonymization(
  ref: string,
  jobId: string,
  note = '',
  options: { async?: boolean } = {},
): Promise<AnonymizationJob | AnonymizationAsyncAck> {
  const query = options.async ? '?async=true' : ''
  return request<AnonymizationJob | AnonymizationAsyncAck>(
    `${base(ref)}/${encodeURIComponent(jobId)}/apply${query}`,
    { method: 'POST', body: JSON.stringify({ note }) },
  )
}

/** 人工替换图片（图片内 OCR 文字 / Logo 的唯一可靠脱敏路径）。 */
export function replaceAnonymizationImage(
  ref: string,
  jobId: string,
  file: File,
  target: { finding_id?: string; part?: string } = {},
): Promise<AnonymizationJob> {
  const form = new FormData()
  form.append('file', file)
  if (target.finding_id) form.append('finding_id', target.finding_id)
  if (target.part) form.append('part', target.part)
  return uploadForm<AnonymizationJob>(
    `${base(ref)}/${encodeURIComponent(jobId)}/images/replace`,
    form,
  )
}

/** 人工复核图片：OCR 未命中也必须复核（reviewed_clean 确认无身份信息 / flagged 标记需替换）。 */
export function reviewAnonymizationImage(
  ref: string,
  jobId: string,
  input: { part?: string; media?: string; decision: 'reviewed_clean' | 'flagged'; note?: string },
): Promise<AnonymizationJob> {
  return request<AnonymizationJob>(`${base(ref)}/${encodeURIComponent(jobId)}/images/review`, {
    method: 'POST',
    body: JSON.stringify(input),
  })
}

export function isAsyncAck(
  value: AnonymizationScanResponse | AnonymizationJob | AnonymizationAsyncAck,
): value is AnonymizationAsyncAck {
  return Boolean(value && 'job_id' in value && 'anonymization_job_id' in value && !('findings' in value))
}

export function getAnonymizationReport(
  ref: string,
  jobId: string,
): Promise<Record<string, unknown>> {
  return request<Record<string, unknown>>(
    `${base(ref)}/${encodeURIComponent(jobId)}/report`,
  )
}

export function exportAnonymizationReport(
  ref: string,
  jobId: string,
): Promise<{ blob: Blob; filename: string }> {
  return requestBlob(
    `${base(ref)}/${encodeURIComponent(jobId)}/report?format=markdown`,
    undefined,
    'anonymization-report.md',
  )
}

export function cancelAnonymization(
  ref: string,
  jobId: string,
): Promise<Record<string, unknown>> {
  return request<Record<string, unknown>>(`${base(ref)}/${encodeURIComponent(jobId)}`, {
    method: 'DELETE',
  })
}
