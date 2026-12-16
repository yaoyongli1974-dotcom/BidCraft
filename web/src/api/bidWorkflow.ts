import { request, requestBlob, uploadForm } from '../lib/http'
import type { BidMilestone, BidTask } from '../lib/types'

function base(ref: string): string {
  return `/projects/${encodeURIComponent(ref)}`
}

export async function getMilestones(ref: string): Promise<BidMilestone[]> {
  const data = await request<unknown>(`${base(ref)}/milestones`)
  const items = Array.isArray(data)
    ? data
    : (data as { milestones?: unknown[] } | null)?.milestones
  return Array.isArray(items) ? (items as BidMilestone[]) : []
}

export async function seedMilestones(ref: string): Promise<BidMilestone[]> {
  const data = await request<unknown>(`${base(ref)}/milestones/seed`, { method: 'POST' })
  const items = Array.isArray(data)
    ? data
    : (data as { milestones?: unknown[] } | null)?.milestones
  return Array.isArray(items) ? (items as BidMilestone[]) : []
}

export function createMilestone(ref: string, payload: Record<string, unknown>) {
  return request<BidMilestone>(`${base(ref)}/milestones`, {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function updateMilestone(ref: string, milestoneId: string, payload: Record<string, unknown>) {
  return request<BidMilestone>(
    `${base(ref)}/milestones/${encodeURIComponent(milestoneId)}`,
    { method: 'PUT', body: JSON.stringify(payload) },
  )
}

export function advanceMilestone(ref: string, milestoneId: string, payload: { note?: string; updated_at?: string }) {
  return request<BidMilestone>(
    `${base(ref)}/milestones/${encodeURIComponent(milestoneId)}/advance`,
    { method: 'POST', body: JSON.stringify(payload) },
  )
}

export function rollbackMilestone(ref: string, milestoneId: string, payload: { reason: string; to_status?: string; updated_at?: string }) {
  return request<BidMilestone>(
    `${base(ref)}/milestones/${encodeURIComponent(milestoneId)}/rollback`,
    { method: 'POST', body: JSON.stringify(payload) },
  )
}

export function deleteMilestone(ref: string, milestoneId: string) {
  return request<Record<string, unknown>>(
    `${base(ref)}/milestones/${encodeURIComponent(milestoneId)}`,
    { method: 'DELETE' },
  )
}

export async function getTasks(ref: string, filters: Record<string, string | boolean> = {}): Promise<BidTask[]> {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(filters)) {
    if (value === true) search.set(key, 'true')
    else if (typeof value === 'string' && value.trim()) search.set(key, value)
  }
  const query = search.toString()
  const data = await request<unknown>(`${base(ref)}/tasks${query ? `?${query}` : ''}`)
  const items = Array.isArray(data) ? data : (data as { tasks?: unknown[] } | null)?.tasks
  return Array.isArray(items) ? (items as BidTask[]) : []
}

export function createTask(ref: string, payload: Record<string, unknown>) {
  return request<BidTask>(`${base(ref)}/tasks`, {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function updateTask(ref: string, taskId: string, payload: Record<string, unknown>) {
  return request<BidTask>(`${base(ref)}/tasks/${encodeURIComponent(taskId)}`, {
    method: 'PUT',
    body: JSON.stringify(payload),
  })
}

export function rectifyTask(ref: string, taskId: string, payload: { note: string; updated_at?: string }) {
  return request<BidTask>(`${base(ref)}/tasks/${encodeURIComponent(taskId)}/rectify`, {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function deleteTask(ref: string, taskId: string) {
  return request<Record<string, unknown>>(`${base(ref)}/tasks/${encodeURIComponent(taskId)}`, {
    method: 'DELETE',
  })
}

export function uploadTaskAttachment(ref: string, taskId: string, file: File) {
  const form = new FormData()
  form.append('file', file)
  return uploadForm<BidTask>(
    `${base(ref)}/tasks/${encodeURIComponent(taskId)}/attachments`,
    form,
  )
}

export function downloadTaskAttachment(ref: string, taskId: string, storedName: string) {
  return requestBlob(
    `${base(ref)}/tasks/${encodeURIComponent(taskId)}/attachments/${encodeURIComponent(storedName)}`,
    undefined,
    storedName,
  )
}

export function deleteTaskAttachment(ref: string, taskId: string, storedName: string) {
  return request<Record<string, unknown>>(
    `${base(ref)}/tasks/${encodeURIComponent(taskId)}/attachments/${encodeURIComponent(storedName)}`,
    { method: 'DELETE' },
  )
}
