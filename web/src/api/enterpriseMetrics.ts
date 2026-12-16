import { request } from '../lib/http'
import type { EnterpriseBidMetrics, ProjectOutcome } from '../lib/types'

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}
}

export function getEnterpriseBidMetrics(enterpriseId: string): Promise<EnterpriseBidMetrics> {
  return request<EnterpriseBidMetrics>(
    `/enterprise/${encodeURIComponent(enterpriseId)}/metrics`,
  )
}

/** 未登记结果时后端返回 outcome: null，不推断中标/未中标。 */
export async function getProjectOutcome(ref: string): Promise<ProjectOutcome | null> {
  const data = await request<unknown>(`/projects/${encodeURIComponent(ref)}/outcome`)
  const raw = asRecord(data)
  const outcome = raw.outcome
  return outcome && typeof outcome === 'object' && !Array.isArray(outcome)
    ? (outcome as ProjectOutcome)
    : null
}

export async function setProjectOutcome(
  ref: string,
  payload: { result: string; reason_code?: string; reason_text?: string; note?: string },
): Promise<ProjectOutcome> {
  const data = await request<unknown>(`/projects/${encodeURIComponent(ref)}/outcome`, {
    method: 'PUT',
    body: JSON.stringify(payload),
  })
  const raw = asRecord(data)
  const outcome = raw.outcome
  return (outcome && typeof outcome === 'object' ? outcome : raw) as ProjectOutcome
}

export function deleteProjectOutcome(ref: string): Promise<Record<string, unknown>> {
  return request<Record<string, unknown>>(`/projects/${encodeURIComponent(ref)}/outcome`, {
    method: 'DELETE',
  })
}
