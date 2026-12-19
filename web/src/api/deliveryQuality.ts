import { request, uploadForm } from '../lib/http'
import type { DeliveryQaCheck, DeliveryQaStatus } from '../lib/types'

function base(ref: string): string {
  return `/projects/${encodeURIComponent(ref)}/delivery-quality`
}

export function uploadDeliveryCheck(
  ref: string,
  file: File,
  reportType = 'full',
): Promise<DeliveryQaCheck> {
  const form = new FormData()
  form.append('file', file)
  form.append('report_type', reportType)
  return uploadForm<DeliveryQaCheck>(`${base(ref)}/checks`, form)
}

export function checkDeliveryArtifact(
  ref: string,
  payload: {
    artifact_id?: string
    delivery_id?: string
    source_file_id?: string
    from_export?: boolean
    report_type?: string
    async?: boolean
  },
): Promise<DeliveryQaCheck | { job_id: string; status: string; artifact_id?: string }> {
  return request<DeliveryQaCheck>(`${base(ref)}/checks`, {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function listDeliveryChecks(ref: string, limit = 20): Promise<DeliveryQaCheck[]> {
  return request<DeliveryQaCheck[]>(`${base(ref)}/checks?limit=${limit}`)
}

export function getDeliveryCheck(ref: string, checkId: string): Promise<DeliveryQaCheck> {
  return request<DeliveryQaCheck>(`${base(ref)}/checks/${encodeURIComponent(checkId)}`)
}

export function getDeliveryReport(
  ref: string,
  checkId: string,
  type?: string,
): Promise<Record<string, unknown>> {
  const query = type ? `?type=${encodeURIComponent(type)}` : ''
  return request<Record<string, unknown>>(
    `${base(ref)}/checks/${encodeURIComponent(checkId)}/report${query}`,
  )
}

export function waiveDeliveryCheck(
  ref: string,
  checkId: string,
  reason: string,
): Promise<Record<string, unknown>> {
  return request<Record<string, unknown>>(
    `${base(ref)}/checks/${encodeURIComponent(checkId)}/waive`,
    { method: 'POST', body: JSON.stringify({ reason }) },
  )
}

export function getDeliveryStatus(ref: string): Promise<DeliveryQaStatus> {
  return request<DeliveryQaStatus>(`${base(ref)}/status`)
}
