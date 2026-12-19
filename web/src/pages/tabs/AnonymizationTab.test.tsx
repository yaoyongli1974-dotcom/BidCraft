import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { AnonymizationPanel } from '../../components/AnonymizationPanel'
import * as api from '../../api/anonymization'
import { downloadBlob } from '../../api/generation'

vi.mock('../../context/useToast', () => ({
  useToast: () => ({
    notify: vi.fn(),
    success: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
    warning: vi.fn(),
    dismiss: vi.fn(),
  }),
}))
vi.mock('../../api/generation', () => ({ downloadBlob: vi.fn() }))
vi.mock('../../api/anonymization', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/anonymization')>()
  return {
    ...actual,
    listAnonymizationJobs: vi.fn(),
    getAnonymizationJob: vi.fn(),
    uploadAnonymizationScan: vi.fn(),
    confirmAnonymization: vi.fn(),
    applyAnonymization: vi.fn(),
    exportAnonymizationReport: vi.fn(),
    cancelAnonymization: vi.fn(),
    replaceAnonymizationImage: vi.fn(),
    reviewAnonymizationImage: vi.fn(),
  }
})

const HIGH_RISK = {
  finding_id: 'f-1',
  category: 'company_name',
  risk: 'high',
  action: 'replace',
  matched_text: '某某科技有限公司',
  placeholder: '[投标人名称]',
  location: 'p1/t2',
  occurrences: 1,
  verdict: 'pending',
}
const JOB = {
  id: 'job-1',
  project_id: 'p1',
  status: 'scanned',
  message: '',
  source_filename: 'bid.docx',
  source_sha256: 'a'.repeat(64),
  counts: { found: 2, auto: 1, pending: 1 },
  unchecked: [],
  rules_version: 'v1',
  residual: [],
  validation: {},
  passed: false,
  created_by: 'owner',
  findings: [HIGH_RISK],
}

describe('AnonymizationPanel 暗标脱敏入口', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(api.listAnonymizationJobs).mockResolvedValue([JOB])
    vi.mocked(api.getAnonymizationJob).mockResolvedValue(JOB)
  })

  it('展示敏感信息统计与高风险待确认，未确认时禁止生成副本', async () => {
    render(<AnonymizationPanel projectRef="p1" canWrite />)
    expect(await screen.findByText(/高风险未确认 1/)).toBeTruthy()
    expect(screen.getByText(/某某科技有限公司/)).toBeTruthy()
    const apply = screen.getByRole('button', { name: /生成脱敏副本并二次扫描/ })
    expect((apply as HTMLButtonElement).disabled).toBe(true)
  })

  it('确认高风险项后可生成副本并显示二次扫描结果', async () => {
    const confirmed = { ...JOB, findings: [{ ...HIGH_RISK, verdict: 'confirmed' }] }
    const applied = {
      ...confirmed,
      status: 'applied',
      passed: true,
      sanitized_sha256: 'b'.repeat(64),
      sanitized_filename: 'anonymized.docx',
    }
    vi.mocked(api.confirmAnonymization).mockImplementation(async () => {
      vi.mocked(api.getAnonymizationJob).mockResolvedValue(applied)
      return confirmed
    })
    vi.mocked(api.applyAnonymization).mockResolvedValue(applied)
    render(<AnonymizationPanel projectRef="p1" canWrite />)
    fireEvent.click(await screen.findByRole('button', { name: '确认处理' }))
    await waitFor(() => expect(api.confirmAnonymization).toHaveBeenCalled())
    const apply = await screen.findByRole('button', { name: /生成脱敏副本并二次扫描/ })
    await waitFor(() => expect((apply as HTMLButtonElement).disabled).toBe(false))
    fireEvent.click(apply)
    await waitFor(() => expect(api.applyAnonymization).toHaveBeenCalledWith('p1', 'job-1'))
    expect(await screen.findByText(/已生成脱敏副本并通过二次扫描|原文件 SHA256 保持不变/)).toBeTruthy()
  })

  it('只读用户看不到上传与确认入口，可下载报告', async () => {
    vi.mocked(api.exportAnonymizationReport).mockResolvedValue({
      blob: new Blob(['# report']),
      filename: 'report.md',
    })
    render(<AnonymizationPanel projectRef="p1" canWrite={false} />)
    await screen.findByText(/高风险未确认 1/)
    expect(screen.queryByRole('button', { name: /上传 DOCX 扫描/ })).toBeNull()
    expect(screen.queryByRole('button', { name: '确认处理' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '下载脱敏报告' }))
    await waitFor(() => expect(downloadBlob).toHaveBeenCalled())
  })
})

describe('AnonymizationPanel 异步与图片脱敏（v0.35.0 RC1）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(api.listAnonymizationJobs).mockResolvedValue([JOB])
  })

  it('大文件返回 202 队列指针后轮询到扫描完成', async () => {
    const queued = { ...JOB, status: 'queued', findings: [] }
    const scanned = { ...JOB, status: 'scanned' }
    vi.mocked(api.uploadAnonymizationScan).mockResolvedValue({
      job_id: 'q-1',
      anonymization_job_id: 'job-1',
      status: 'queued',
      phase: 'scan',
    })
    vi.mocked(api.getAnonymizationJob).mockResolvedValue(JOB)
    render(<AnonymizationPanel projectRef="p1" canWrite />)
    await screen.findByText(/高风险未确认 1/)
    vi.mocked(api.getAnonymizationJob).mockResolvedValueOnce(queued).mockResolvedValue(scanned)
    const input = screen.getByLabelText('上传待脱敏 DOCX') as HTMLInputElement
    fireEvent.change(input, { target: { files: [new File(['x'], 'big.docx')] } })
    await waitFor(() =>
      expect(api.uploadAnonymizationScan).toHaveBeenCalledWith('p1', expect.anything()),
    )
    expect(
      await screen.findByText(/已提交后台暗标扫描|大文件已进入后台扫描队列/),
    ).toBeTruthy()
    // 轮询（1.5s）后显示待确认状态
    expect(await screen.findByText('待确认', {}, { timeout: 4000 })).toBeTruthy()
  })

  it('图片未检查 / OCR 失败会展示并不能通过；替换图片后登记 SHA256', async () => {
    const imageJob = {
      ...JOB,
      status: 'scanned',
      images: [
        {
          part: 'word/media/logo.png',
          media: 'logo.png',
          sha256: 'a'.repeat(64),
          ocr_status: 'failed',
          ocr_text: '',
          has_findings: true,
        },
      ],
      counts: { ...JOB.counts, images_total: 1, images_unchecked: 1, images_replaced: 0 },
    }
    vi.mocked(api.listAnonymizationJobs).mockResolvedValue([imageJob])
    vi.mocked(api.getAnonymizationJob).mockResolvedValue(imageJob)
    const replaced = {
      ...imageJob,
      images: [
        { ...imageJob.images[0], replacement_sha256: 'b'.repeat(64), replaced_by: 'owner' },
      ],
      counts: { ...imageJob.counts, images_unchecked: 0, images_replaced: 1 },
    }
    vi.mocked(api.replaceAnonymizationImage).mockResolvedValue(replaced)
    render(<AnonymizationPanel projectRef="p1" canWrite />)
    expect(await screen.findByText(/OCR 失败（未检查）/)).toBeTruthy()
    expect(screen.getByText(/未检查 1/)).toBeTruthy()
    const input = screen.getByLabelText(/上传替换图片/) as HTMLInputElement
    fireEvent.change(input, {
      target: { files: [new File(['img'], 'clean.png', { type: 'image/png' })] },
    })
    await waitFor(() =>
      expect(api.replaceAnonymizationImage).toHaveBeenCalledWith(
        'p1',
        'job-1',
        expect.anything(),
        { part: 'word/media/logo.png' },
      ),
    )
    expect(await screen.findByText('已人工替换')).toBeTruthy()
    expect(screen.getByText(/替换 SHA256 b{12}/)).toBeTruthy()
  })

  it('存在未替换图片时禁用生成脱敏副本', async () => {
    const imageJob = {
      ...JOB,
      status: 'scanned',
      findings: [{ ...HIGH_RISK, verdict: 'confirmed' }],
      images: [
        {
          part: 'word/media/photo.png',
          media: 'photo.png',
          has_findings: true,
          ocr_status: 'ok',
          ocr_text: '某公司',
        },
      ],
      counts: { ...JOB.counts, pending: 0 },
    }
    vi.mocked(api.listAnonymizationJobs).mockResolvedValue([imageJob])
    vi.mocked(api.getAnonymizationJob).mockResolvedValue(imageJob)
    render(<AnonymizationPanel projectRef="p1" canWrite />)
    await screen.findByRole('button', { name: '上传替换图片' })
    const apply = screen.getByRole('button', { name: /生成脱敏副本并二次扫描/ })
    expect((apply as HTMLButtonElement).disabled).toBe(true)
  })

  it('OCR 未命中的图片必须人工复核：待复核提示 + 确认无身份信息 / 标记需替换', async () => {
    const imageJob = {
      ...JOB,
      status: 'scanned',
      findings: [],
      images: [
        {
          part: 'word/media/scene.png',
          media: 'scene.png',
          has_findings: false,
          ocr_status: 'no_text',
          review_status: 'pending_review',
        },
      ],
      counts: { ...JOB.counts, found: 0, pending: 0, images_review_pending: 1 },
    }
    vi.mocked(api.listAnonymizationJobs).mockResolvedValue([imageJob])
    vi.mocked(api.getAnonymizationJob).mockResolvedValue(imageJob)
    const reviewed = {
      ...imageJob,
      images: [{ ...imageJob.images[0], review_status: 'reviewed_clean', reviewed_by: 'owner' }],
      counts: { ...imageJob.counts, images_review_pending: 0, images_reviewed_clean: 1 },
    }
    vi.mocked(api.reviewAnonymizationImage).mockResolvedValue(reviewed)
    render(<AnonymizationPanel projectRef="p1" canWrite />)
    expect(await screen.findByText(/待人工复核图片 1 张/)).toBeTruthy()
    expect(screen.getAllByText('待人工复核').length).toBeGreaterThan(0)
    fireEvent.click(screen.getByRole('button', { name: '确认无身份信息' }))
    await waitFor(() =>
      expect(api.reviewAnonymizationImage).toHaveBeenCalledWith('p1', 'job-1', {
        part: 'word/media/scene.png',
        media: 'scene.png',
        decision: 'reviewed_clean',
      }),
    )
    expect(await screen.findByText('人工复核：无身份信息')).toBeTruthy()
  })
})
