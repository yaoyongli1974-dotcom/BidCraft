import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { QualificationsPage } from './QualificationsPage'
import type { Qualification } from '../lib/types'
import { ApiError } from '../lib/http'
import { clearQueryCache } from '../lib/queryCache'

const mocks = vi.hoisted(() => ({
  getQualifications: vi.fn(),
  getPreflight: vi.fn(),
  getPersonnel: vi.fn(),
  getEnterprises: vi.fn(),
  getQualification: vi.fn(),
  recognizeCertificate: vi.fn(),
  createQualification: vi.fn(),
  createPersonnel: vi.fn(),
  uploadQualificationEvidence: vi.fn(),
  uploadPersonnelEvidence: vi.fn(),
  updateQualification: vi.fn(),
  updatePersonnel: vi.fn(),
  deleteQualification: vi.fn(),
  deletePersonnel: vi.fn(),
  deleteQualificationEvidence: vi.fn(),
  deletePersonnelEvidence: vi.fn(),
  qualificationEvidenceUrl: vi.fn(
    (id: string, filename: string) =>
      `/my/qualifications/${id}/evidence/${filename}`,
  ),
  getPersonnelEvidenceUrl: vi.fn(
    (id: string, filename: string) => `/my/personnel/${id}/evidence/${filename}`,
  ),
  toast: {
    notify: vi.fn(),
    success: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
    warning: vi.fn(),
    dismiss: vi.fn(),
  },
}))

vi.mock('../api/tender', () => ({
  getQualifications: mocks.getQualifications,
  getPreflight: mocks.getPreflight,
  getPersonnel: mocks.getPersonnel,
  getQualification: mocks.getQualification,
  recognizeCertificate: mocks.recognizeCertificate,
  createQualification: mocks.createQualification,
  createPersonnel: mocks.createPersonnel,
  uploadQualificationEvidence: mocks.uploadQualificationEvidence,
  uploadPersonnelEvidence: mocks.uploadPersonnelEvidence,
  updateQualification: mocks.updateQualification,
  updatePersonnel: mocks.updatePersonnel,
  deleteQualification: mocks.deleteQualification,
  deletePersonnel: mocks.deletePersonnel,
  deleteQualificationEvidence: mocks.deleteQualificationEvidence,
  deletePersonnelEvidence: mocks.deletePersonnelEvidence,
  qualificationEvidenceUrl: mocks.qualificationEvidenceUrl,
  getPersonnelEvidenceUrl: mocks.getPersonnelEvidenceUrl,
}))
vi.mock('../api/enterprise', () => ({
  getEnterprises: mocks.getEnterprises,
}))
vi.mock('../context/useToast', () => ({ useToast: () => mocks.toast }))
vi.mock('../context/useConfirm', () => ({ useConfirm: () => vi.fn() }))

function qualification(overrides: Partial<Qualification> = {}): Qualification {
  return {
    id: 'q-new',
    kind: 'license',
    name: '电子与智能化工程专业承包二级',
    holder: '示例公司',
    cert_no: 'D-001',
    issuer: '省住建厅',
    valid_from: '2024-01-01',
    valid_to: '2027-01-01',
    note: '',
    evidence: [],
    status: 'valid',
    days_left: 400,
    created_at: null,
    updated_at: null,
    ...overrides,
  }
}

function renderPage() {
  return render(
    <MemoryRouter>
      <QualificationsPage />
    </MemoryRouter>,
  )
}

describe('QualificationsPage 证书识别录入', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    clearQueryCache()
    mocks.getQualifications.mockResolvedValue([])
    mocks.getPersonnel.mockResolvedValue([])
    mocks.getEnterprises.mockResolvedValue([])
    mocks.getPreflight.mockResolvedValue({
      deadline: '2026-12-03',
      items: [],
      summary: { ok: 0, warn: 0, missing: 0, total: 0 },
    })
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('OCR 草稿自动预填表单，人工修正后创建并上传同一份扫描件', async () => {
    const file = new File(['cert'], 'cert.png', { type: 'image/png' })
    mocks.recognizeCertificate.mockResolvedValue({
      target: 'qualification',
      kind: 'license',
      name: '电子与智能化工程专业承包二级',
      holder: '示例公司',
      cert_no: 'D-001',
      issuer: '省住建厅',
      valid_from: '2024-01-01',
      valid_to: '2027-01-01',
      title: '',
      specialty: '',
      social_months: null,
      confidence: 0.91,
      warnings: [],
      raw_text_preview: '证书正文',
    })
    const created = qualification()
    mocks.createQualification.mockResolvedValue(created)
    mocks.uploadQualificationEvidence.mockResolvedValue(
      qualification({
        evidence: [
          {
            filename: 'cert.png',
            size: file.size,
            mime: file.type,
            uploaded_at: null,
          },
        ],
      }),
    )

    renderPage()
    await screen.findByRole('heading', { name: '资质与自查' })

    const uploadButtons = await screen.findAllByRole('button', {
      name: /上传证书识别/,
    })
    fireEvent.click(uploadButtons[0])
    const dialog = await screen.findByRole('dialog')

    const fileInput = dialog.querySelector('#certificate-file') as HTMLInputElement
    fireEvent.change(fileInput, { target: { files: [file] } })
    fireEvent.click(
      within(dialog).getByRole('button', { name: '上传证书并自动识别' }),
    )

    expect(
      await within(dialog).findByDisplayValue('电子与智能化工程专业承包二级'),
    ).toBeTruthy()
    expect(mocks.recognizeCertificate).toHaveBeenCalledWith(file, 'qualification')

    const certNo = dialog.querySelector('#cert-no') as HTMLInputElement
    fireEvent.change(certNo, { target: { value: 'D-999' } })
    fireEvent.click(
      within(dialog).getByRole('button', { name: '保存并上传扫描件' }),
    )

    await waitFor(() => {
      expect(mocks.createQualification).toHaveBeenCalledTimes(1)
    })
    expect(mocks.createQualification.mock.calls[0][0]).toMatchObject({
      kind: 'license',
      name: '电子与智能化工程专业承包二级',
      cert_no: 'D-999',
      issuer: '省住建厅',
      valid_from: '2024-01-01',
      valid_to: '2027-01-01',
    })
    await waitFor(() => {
      expect(mocks.uploadQualificationEvidence).toHaveBeenCalledWith('q-new', file)
    })
    expect(mocks.toast.success).toHaveBeenCalledWith(
      '资质已登记',
      '电子与智能化工程专业承包二级',
    )
  })

  it('创建遇到 409 不落库，提示并可切换到已有记录编辑', async () => {
    const existing = qualification({ id: 'q-dup', name: '已登记的营业执照' })
    mocks.getQualifications.mockResolvedValue([existing])
    const file = new File(['cert'], 'cert.png', { type: 'image/png' })
    mocks.recognizeCertificate.mockResolvedValue({
      target: 'qualification',
      kind: 'license',
      name: '电子与智能化工程专业承包二级',
      holder: '示例公司',
      cert_no: 'D-001',
      issuer: '省住建厅',
      valid_from: '2024-01-01',
      valid_to: '2027-01-01',
      title: '',
      specialty: '',
      social_months: null,
      confidence: 0.9,
      warnings: [],
      raw_text_preview: '',
    })
    mocks.createQualification.mockRejectedValue(
      new ApiError(409, {
        message: '已存在相同证书号的记录，请在现有记录上更新',
        duplicate_id: 'q-dup',
        reason: 'cert_no',
      }),
    )

    renderPage()
    await screen.findByRole('heading', { name: '资质与自查' })
    const uploadButtons = await screen.findAllByRole('button', {
      name: /上传证书识别/,
    })
    fireEvent.click(uploadButtons[0])
    const dialog = await screen.findByRole('dialog')
    fireEvent.change(
      dialog.querySelector('#certificate-file') as HTMLInputElement,
      { target: { files: [file] } },
    )
    fireEvent.click(
      within(dialog).getByRole('button', { name: '上传证书并自动识别' }),
    )
    await within(dialog).findByDisplayValue('电子与智能化工程专业承包二级')
    fireEvent.click(
      within(dialog).getByRole('button', { name: '保存并上传扫描件' }),
    )

    expect(
      await within(dialog).findByText(
        '已存在相同证书号的记录，请在现有记录上更新',
      ),
    ).toBeTruthy()
    expect(mocks.uploadQualificationEvidence).not.toHaveBeenCalled()
    fireEvent.click(
      within(dialog).getByRole('button', { name: '编辑已有记录' }),
    )

    expect(await screen.findByText('编辑资质')).toBeTruthy()
    expect(screen.getByDisplayValue('已登记的营业执照')).toBeTruthy()
  })

  it('人员证书识别把 holder 预填为姓名、name 预填为证书名称', async () => {
    const file = new File(['cert'], 'person.png', { type: 'image/png' })
    mocks.recognizeCertificate.mockResolvedValue({
      target: 'personnel',
      kind: 'person',
      name: '一级建造师注册证书',
      holder: '张三',
      cert_no: 'P-2026-001',
      issuer: '住房和城乡建设部',
      valid_from: '2023-05-01',
      valid_to: '2026-04-30',
      title: '项目经理',
      specialty: '机电工程',
      social_months: 24,
      confidence: 0.9,
      warnings: [],
      raw_text_preview: '',
    })

    renderPage()
    await screen.findByRole('heading', { name: '资质与自查' })
    const uploadButtons = await screen.findAllByRole('button', {
      name: /上传证书识别/,
    })
    fireEvent.click(uploadButtons[1])
    const dialog = await screen.findByRole('dialog')

    const fileInput = dialog.querySelector('#certificate-file') as HTMLInputElement
    fireEvent.change(fileInput, { target: { files: [file] } })
    fireEvent.click(
      within(dialog).getByRole('button', { name: '上传证书并自动识别' }),
    )

    expect(await within(dialog).findByDisplayValue('张三')).toBeTruthy()
    expect(
      within(dialog).getByDisplayValue('一级建造师注册证书'),
    ).toBeTruthy()
    expect(
      (dialog.querySelector('#cert-person-social-months') as HTMLInputElement)
        .value,
    ).toBe('24')
  })

  it('自查项关联共享资质时读取单条资质并打开证据弹窗', async () => {
    mocks.getQualifications.mockResolvedValue([])
    mocks.getPreflight.mockResolvedValue({
      deadline: '2026-12-03',
      items: [
        {
          key: 'license',
          label: '营业执照',
          kinds: ['license'],
          hint: '需在有效期内',
          status: 'ok',
          qualification_id: 'shared-1',
          name: '共享营业执照',
          valid_to: '2027-01-01',
          evidence_count: 0,
        },
      ],
      summary: { ok: 1, warn: 0, missing: 0, total: 1 },
    })
    mocks.getQualification.mockResolvedValue(
      qualification({ id: 'shared-1', name: '共享营业执照' }),
    )

    renderPage()
    const uploadButton = await screen.findByRole('button', {
      name: '上传证据',
    })
    fireEvent.click(uploadButton)

    await waitFor(() => {
      expect(mocks.getQualification).toHaveBeenCalledWith('shared-1')
    })
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('共享营业执照')).toBeTruthy()
    expect(within(dialog).getByText('还没有存证文件')).toBeTruthy()
  })
})
