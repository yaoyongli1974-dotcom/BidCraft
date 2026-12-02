import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  deletePersonnelEvidence,
  getPersonnel,
  getPersonnelEvidenceUrl,
  getQualification,
  normalizeCertificateDraft,
  recognizeCertificate,
  uploadPersonnelEvidence,
} from './tender'
import { ApiError } from '../lib/http'

class FakeXhr {
  static instances: FakeXhr[] = []
  status = 0
  statusText = ''
  responseText = ''
  responseType = ''
  withCredentials = false
  aborted = false
  method = ''
  url = ''
  body: unknown = null
  upload: { onprogress?: (event: ProgressEvent) => void } = {}
  onload: (() => void) | null = null
  onerror: (() => void) | null = null
  onabort: (() => void) | null = null

  constructor() {
    FakeXhr.instances.push(this)
  }

  open(method: string, url: string) {
    this.method = method
    this.url = url
  }

  send(body?: unknown) {
    this.body = body
  }

  abort() {
    this.aborted = true
    this.onabort?.()
  }

  respond(status: number, text: string) {
    this.status = status
    this.responseText = text
    this.onload?.()
  }
}

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

describe('证书识别与人员证据 API', () => {
  beforeEach(() => {
    FakeXhr.instances = []
    vi.stubGlobal('XMLHttpRequest', FakeXhr)
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('recognizeCertificate 以 multipart 提交 file + target 并归一化草稿', async () => {
    const file = new File(['cert'], 'cert.pdf', { type: 'application/pdf' })
    const pending = recognizeCertificate(file, 'qualification')
    const xhr = FakeXhr.instances[0]
    expect(xhr.method).toBe('POST')
    expect(xhr.url).toBe('/my/certificates/recognize')
    const form = xhr.body as FormData
    expect((form.get('file') as File).name).toBe('cert.pdf')
    expect(form.get('target')).toBe('qualification')

    xhr.respond(
      200,
      JSON.stringify({
        target: 'qualification',
        kind: 'safety',
        name: '安全生产许可证',
        holder: '示例公司',
        cert_no: 'AQ-001',
        issuer: '省住建厅',
        valid_from: '2025-01-01',
        valid_to: '2028-01-01',
        confidence: 88,
        warnings: ['请核对有效期', ''],
        raw_text_preview: '证书正文',
      }),
    )

    await expect(pending).resolves.toMatchObject({
      target: 'qualification',
      kind: 'safety',
      name: '安全生产许可证',
      holder: '示例公司',
      cert_no: 'AQ-001',
      issuer: '省住建厅',
      valid_from: '2025-01-01',
      valid_to: '2028-01-01',
      confidence: 0.88,
      warnings: ['请核对有效期'],
      raw_text_preview: '证书正文',
      social_months: null,
    })
  })

  it('normalizeCertificateDraft 保留调用方 target 并收敛社保月数', () => {
    expect(normalizeCertificateDraft(null)).toBeNull()
    expect(
      normalizeCertificateDraft(
        {
          kind: 'person',
          name: '张工',
          social_months: 999,
          confidence: -3,
          warnings: 'bad',
        },
        'personnel',
      ),
    ).toMatchObject({
      target: 'personnel',
      name: '张工',
      social_months: 600,
      confidence: 0,
      warnings: [],
    })
    expect(
      normalizeCertificateDraft({ confidence: 'high' }, 'qualification')
        ?.confidence,
    ).toBe(0.9)
    expect(
      normalizeCertificateDraft({ confidence: 'medium' }, 'qualification')
        ?.confidence,
    ).toBe(0.6)
  })

  it('getQualification 使用单条接口并读取企业共享资质', async () => {
    const fetchMock = vi.fn(async (_path: RequestInfo | URL, _init?: RequestInit) =>
      jsonResponse({
        qualification: { id: 'q/1', kind: 'license', name: '共享营业执照' },
      }),
    )
    vi.stubGlobal('fetch', fetchMock)

    const qualification = await getQualification('q/1')
    expect(fetchMock.mock.calls[0][0]).toBe('/my/qualifications/q%2F1')
    expect(qualification).toMatchObject({
      id: 'q/1',
      kind: 'license',
      name: '共享营业执照',
    })
  })

  it('getPersonnel(id) 读取单条人员并归一化证书字段与证据', async () => {
    const fetchMock = vi.fn(async (_path: RequestInfo | URL, _init?: RequestInit) =>
      jsonResponse({
        id: 'p/1',
        name: '张工',
        cert_name: '二级建造师注册证书',
        issuer: '省住建厅',
        valid_from: '2024-01-01',
        valid_to: '2027-01-01',
        evidence: [{ filename: 'cert.pdf', size: 10, mime: 'application/pdf' }],
      }),
    )
    vi.stubGlobal('fetch', fetchMock)

    const person = await getPersonnel('p/1')
    expect(fetchMock.mock.calls[0][0]).toBe('/my/personnel/p%2F1')
    expect(person).toMatchObject({
      id: 'p/1',
      cert_name: '二级建造师注册证书',
      issuer: '省住建厅',
      valid_from: '2024-01-01',
      valid_to: '2027-01-01',
    })
    expect(person.evidence).toHaveLength(1)
  })

  it('uploadPersonnelEvidence 上传后返回带证据的人员，delete 使用编码后的证据 URL', async () => {
    const file = new File(['cert'], 'cert.png', { type: 'image/png' })
    const pending = uploadPersonnelEvidence('p/1', file)
    const xhr = FakeXhr.instances[0]
    expect(xhr.url).toBe('/my/personnel/p%2F1/evidence')
    const form = xhr.body as FormData
    expect((form.get('file') as File).name).toBe('cert.png')

    xhr.respond(
      201,
      JSON.stringify({
        id: 'p/1',
        name: '张工',
        evidence: [{ filename: 'cert.png', size: 4, mime: 'image/png' }],
      }),
    )
    const person = await pending
    expect(person.evidence[0].filename).toBe('cert.png')

    expect(getPersonnelEvidenceUrl('p/1', '证书 1.png')).toBe(
      '/my/personnel/p%2F1/evidence/%E8%AF%81%E4%B9%A6%201.png',
    )

    const fetchMock = vi.fn(async (_path: RequestInfo | URL, _init?: RequestInit) =>
      jsonResponse({ deleted: true, id: 'p/1', filename: '证书 1.png' }),
    )
    vi.stubGlobal('fetch', fetchMock)
    await expect(deletePersonnelEvidence('p/1', '证书 1.png')).resolves.toEqual({
      deleted: true,
      id: 'p/1',
      filename: '证书 1.png',
    })
    expect(fetchMock.mock.calls[0][0]).toBe(
      '/my/personnel/p%2F1/evidence/%E8%AF%81%E4%B9%A6%201.png',
    )
    expect((fetchMock.mock.calls[0][1] as RequestInit).method).toBe('DELETE')
  })

  it('识别失败时保留 ApiError 供界面提示', async () => {
    const file = new File(['cert'], 'cert.pdf', { type: 'application/pdf' })
    const pending = recognizeCertificate(file, 'personnel')
    const xhr = FakeXhr.instances[0]
    xhr.respond(422, JSON.stringify({ detail: '无法识别证书内容' }))
    await expect(pending).rejects.toBeInstanceOf(ApiError)
    await expect(pending).rejects.toMatchObject({ message: '无法识别证书内容' })
  })
})
