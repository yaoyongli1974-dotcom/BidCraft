import { request, requestBlob, uploadForm } from '../lib/http'
import type { AnonymizationJob } from '../lib/types'

function base(ref: string): string {
  return `/projects/${encodeURIComponent(ref)}/anonymization`
}

export async function uploadAnonymizationScan(ref: string, file: File): Promise<AnonymizationJob> {
  const form = new FormData()
  form.append('file', file)
  return uploadForm<AnonymizationJob>(`${base(ref)}/scan`, form)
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
): Promise<AnonymizationJob> {
  return request<AnonymizationJob>(`${base(ref)}/${encodeURIComponent(jobId)}/apply`, {
    method: 'POST',
    body: JSON.stringify({ note }),
  })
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
