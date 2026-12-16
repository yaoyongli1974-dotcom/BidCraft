import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { QualityDiffPanel } from '../../components/QualityDiffPanel'
import * as api from '../../api/evaluation'

vi.mock('../../api/evaluation', () => ({
  listEvaluationReports: vi.fn(),
  getQualityReportDiff: vi.fn(),
}))

const REPORTS = [
  { id: 'r2', project_id: 'p1', report_version: 2, overall_score: 88, grade: 'B', verdict: 'pass', dimensions: [], summary: {}, risk_summary: {}, created_by: 'u', created_at: null, findings: [] },
  { id: 'r1', project_id: 'p1', report_version: 1, overall_score: 70, grade: 'C', verdict: 'warn', dimensions: [], summary: {}, risk_summary: {}, created_by: 'u', created_at: null, findings: [] },
]

const DIFF = {
  project_id: 'p1',
  from: { id: 'r1', report_version: 1 },
  to: { id: 'r2', report_version: 2 },
  summary: {
    total_from: 3,
    total_to: 2,
    added: 1,
    fixed: 1,
    persisting: 1,
    reopened: 0,
    escalated: 0,
    deescalated: 0,
    unmatched: 1,
    blocking_from: 1,
    blocking_to: 0,
    score_delta: 18,
  },
  dimensions: [
    { key: 'coverage', label: '覆盖', from_score: 60, to_score: 80, delta: 20 },
  ],
  findings: {
    added: [{ to_finding: { id: 'f-new', title: '新增格式问题', level: 'major' } }],
    fixed: [{ from_finding: { id: 'f-old', title: '缺少评分响应', level: 'major' } }],
    persisting: [],
    reopened: [],
    escalated: [],
    deescalated: [],
    unmatched: [{ side: 'from', title: '仅标题问题', reason: '仅标题相同，不能判定已修复' }],
  },
  lineage: { directly_linked: true },
  digest: 'd'.repeat(64),
}

describe('QualityTab 版本比较视图', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(api.listEvaluationReports).mockResolvedValue(REPORTS as never)
    vi.mocked(api.getQualityReportDiff).mockResolvedValue(DIFF as never)
  })

  it('默认选中相邻版本并展示新增/修复/遗留/阻断变化', async () => {
    render(<QualityDiffPanel projectRef="p1" />)
    await waitFor(() => expect(api.listEvaluationReports).toHaveBeenCalled())
    fireEvent.click(screen.getByRole('button', { name: '比较' }))
    await waitFor(() => expect(api.getQualityReportDiff).toHaveBeenCalledWith('p1', 'r1', 'r2'))
    expect(await screen.findByText(/总问题 3 → 2/)).toBeTruthy()
    expect(screen.getByText('已修复 1')).toBeTruthy()
    expect(screen.getByText('新增 1')).toBeTruthy()
    expect(screen.getByText('持续 1')).toBeTruthy()
    expect(screen.getByText(/阻断问题 1 → 0/)).toBeTruthy()
    expect(screen.getByText(/新增格式问题/)).toBeTruthy()
    expect(screen.getByText(/缺少评分响应/)).toBeTruthy()
    expect(screen.getByText(/仅标题相同，不能判定已修复/)).toBeTruthy()
    expect(screen.getByText(/60 → 80/)).toBeTruthy()
  })

  it('相同版本比较给出错误提示', async () => {
    render(<QualityDiffPanel projectRef="p1" />)
    await waitFor(() => expect(api.listEvaluationReports).toHaveBeenCalled())
    fireEvent.change(screen.getByLabelText('目标版本 B'), { target: { value: 'r1' } })
    fireEvent.click(screen.getByRole('button', { name: '比较' }))
    expect(await screen.findByText('请选择两个不同的报告版本进行比较')).toBeTruthy()
    expect(api.getQualityReportDiff).not.toHaveBeenCalled()
  })
})
