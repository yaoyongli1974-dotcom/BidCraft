import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { AuthoringModesPanel } from '../../components/AuthoringModesPanel'
import * as authoring from '../../api/authoring'
import * as generation from '../../api/generation'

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
vi.mock('../../api/authoring', () => ({ getAuthoringModes: vi.fn() }))
vi.mock('../../api/generation', () => ({ generateOutline: vi.fn() }))

const PAYLOAD = {
  project_id: 'p1',
  mode: 'quick',
  current_chapters: 0,
  readiness: {
    ready: true,
    missing_required: [],
    scoring_items: 3,
    scoring_total: 5,
  },
  scoring_item_count: 3,
  modes: [
    { id: 'quick', title: '快速编制', description: '快速生成', ready: true, hints: [] },
    {
      id: 'scoring-driven',
      title: '评分驱动编制',
      description: '围绕评分点',
      ready: true,
      hints: [],
      recommended_structure: [{ heading: '评分项一' }],
    },
    { id: 'custom', title: '定制编制', description: '自定义章节', requires_chapters: true, ready: false, hints: ['需要自定义章节'] },
    { id: 'history', title: '历史方案辅助', description: '企业知识复用', ready: true, hints: [] },
  ],
}

describe('AuthoringModesPanel 多模式编制入口', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(authoring.getAuthoringModes).mockResolvedValue(PAYLOAD)
    vi.mocked(generation.generateOutline).mockResolvedValue({ chapters: [], mode: 'quick' } as never)
  })

  it('展示四种模式与需求完整度、推荐结构', async () => {
    render(<AuthoringModesPanel projectRef="p1" canWrite words={20000} />)
    expect(await screen.findByText('快速编制')).toBeTruthy()
    expect(screen.getByText('评分驱动编制')).toBeTruthy()
    expect(screen.getByText('定制编制')).toBeTruthy()
    expect(screen.getByText('历史方案辅助')).toBeTruthy()
    expect(screen.getByText('需求与事实已就绪')).toBeTruthy()
    fireEvent.click(screen.getByRole('radio', { name: /评分驱动编制/ }))
    expect(screen.getByText(/推荐章节结构/)).toBeTruthy()
  })

  it('定制模式需要章节列表并传递自定义章节与编制要求', async () => {
    const generated = vi.fn()
    render(<AuthoringModesPanel projectRef="p1" canWrite words={15000} onGenerated={generated} />)
    await screen.findByText('快速编制')
    fireEvent.click(screen.getByRole('radio', { name: /定制编制/ }))
    const submit = screen.getByRole('button', { name: /按「定制编制」生成大纲/ })
    expect((submit as HTMLButtonElement).disabled).toBe(true)
    fireEvent.change(screen.getByLabelText('自定义章节列表'), {
      target: { value: '第一章 项目理解\n第二章 技术方案' },
    })
    fireEvent.change(screen.getByLabelText('编制要求'), { target: { value: '突出安全施工' } })
    expect((submit as HTMLButtonElement).disabled).toBe(false)
    fireEvent.click(submit)
    await waitFor(() =>
      expect(generation.generateOutline).toHaveBeenCalledWith('p1', 'custom', 15000, {
        custom_chapters: [{ heading: '第一章 项目理解' }, { heading: '第二章 技术方案' }],
        instructions: '突出安全施工',
      }),
    )
    expect(generated).toHaveBeenCalled()
  })

  it('只读用户看不到生成按钮', async () => {
    render(<AuthoringModesPanel projectRef="p1" canWrite={false} />)
    await screen.findByText('快速编制')
    expect(screen.queryByRole('button', { name: /生成大纲/ })).toBeNull()
  })
})
