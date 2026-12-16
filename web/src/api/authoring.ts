import { request } from '../lib/http'
import type { AuthoringModesPayload } from '../lib/types'

export function getAuthoringModes(ref: string): Promise<AuthoringModesPayload> {
  return request<AuthoringModesPayload>(
    `/projects/${encodeURIComponent(ref)}/authoring/modes`,
  )
}
