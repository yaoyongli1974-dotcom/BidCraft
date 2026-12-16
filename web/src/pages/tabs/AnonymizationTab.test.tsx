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
vi.mock('../../api/anonymization', () => ({
  listAnonymizationJobs: vi.fn(),
  getAnonymizationJob: vi.fn(),
  uploadAnonymizationScan: vi.fn(),
  confirmAnonymization: vi.fn(),
  applyAnonymization: vi.fn(),
  exportAnonymizationReport: vi.fn(),
}))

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
