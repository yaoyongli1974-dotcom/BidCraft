import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { Mock } from 'vitest'
import { SourcesTab } from './SourcesTab'
import { deleteSource, parseProject, uploadSource } from '../../api/project'
import { readError } from '../../lib/http'
import type { Health } from '../../lib/types'

const workspace = vi.hoisted(() => ({
  ref: 'p1',
  basePath: '/app/projects/p1',
  project: { id: 'p1', name: '测试项目', status: 'draft', missing_required: [] },
  sources: [],
  sourcesLoading: false,
  reloadProject: vi.fn(async () => undefined),
  reloadSources: vi.fn(async () => []),
  canWrite: true,
}))

const toast = vi.hoisted(() => ({
  notify: vi.fn(),
  success: vi.fn(),
  error: vi.fn(),
  info: vi.fn(),
  warning: vi.fn(),
  dismiss: vi.fn(),
}))

const confirmStub = vi.hoisted(() =>
  vi.fn(async (_options: { title?: string; description?: string }) => true),
)
const healthState = vi.hoisted(() => ({
  health: { version: 'test', model_configured: false, offline: false, parse_llm: true } as Health,
  error: null as string | null,
  loading: false,
}))

vi.mock('../useWorkspace', () => ({ useWorkspace: () => workspace }))
vi.mock('../../context/useToast', () => ({ useToast: () => toast }))
vi.mock('../../context/useConfirm', () => ({ useConfirm: () => confirmStub }))
vi.mock('../../context/useHealth', () => ({ useHealth: () => healthState }))
vi.mock('../../api/project', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/project')>()
  return {
    ...actual,
    uploadSource: vi.fn(),
    parseProject: vi.fn(),
    deleteSource: vi.fn(),
  }
})

const RULE_RESULT = {
  notes: ['大模型解析：未配置对话模型，本次仅使用规则解析，可能遗漏原文明确内容'],
  missing_required: [],
  identity_warnings: [],
  parse_mode: 'rule',
  llm_used: false,
}

function renderTab() {
  return render(
    <MemoryRouter>
      <SourcesTab />
    </MemoryRouter>,
  )
}

function chooseFile(container: HTMLElement) {
  const input = container.querySelector('input[type="file"]') as HTMLInputElement
  const file = new File(['tender'], 'tender.txt', { type: 'text/plain' })
  fireEvent.change(input, { target: { files: [file] } })
}

describe('SourcesTab 规则解析提示', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    workspace.sources = []
    healthState.health = { version: 'test', model_configured: false, offline: false, parse_llm: true }
    confirmStub.mockResolvedValue(true)
    vi.mocked(uploadSource).mockReset().mockResolvedValue(RULE_RESULT)
    vi.mocked(deleteSource).mockReset().mockResolvedValue(RULE_RESULT)
    vi.mocked(parseProject).mockReset().mockResolvedValue(RULE_RESULT)
  })

  it('未配置大模型时先弹出明确确认，取消后不上传', async () => {
    confirmStub.mockResolvedValue(false)
    const { container } = renderTab()
    chooseFile(container)
    await waitFor(() => expect(confirmStub).toHaveBeenCalled())
    expect(confirmStub).toHaveBeenCalledWith(
      expect.objectContaining({
        title: '当前无法使用大模型解析',
        tone: 'warning',
      }),
    )
    expect(confirmStub.mock.calls[0][0].description).toContain('规则解析')
    expect(uploadSource).not.toHaveBeenCalled()
  })

  it('用户确认后继续上传并走规则解析', async () => {
    const { container } = renderTab()
    chooseFile(container)
    await waitFor(() => expect(uploadSource).toHaveBeenCalledTimes(1))
    expect(confirmStub).toHaveBeenCalledTimes(1)
    expect((uploadSource as Mock).mock.calls[0][3]).toBe('allow_rules_fallback')
    expect(toast.success).toHaveBeenCalled()
  })

  it('大模型解析被关闭时同样先确认', async () => {
    healthState.health = { version: 'test', model_configured: true, offline: false, parse_llm: false }
    const { container } = renderTab()
    chooseFile(container)
    await waitFor(() => expect(confirmStub).toHaveBeenCalled())
    expect(confirmStub.mock.calls[0][0].description).toContain('大模型解析已关闭')
    await waitFor(() => expect(uploadSource).toHaveBeenCalledTimes(1))
    expect((uploadSource as Mock).mock.calls[0][3]).toBe('allow_rules_fallback')
  })

  it('已配置大模型但运行期回退时先失败且不写入，确认后才用规则回退重试', async () => {
    const llmRequiredError = await readError(new Response(JSON.stringify({ detail: { code: 'LLM_REQUIRED_FAILED', message: '大模型解析未通过验收' } }), { status: 409 }))
    vi.mocked(uploadSource).mockReset()
    healthState.health = { version: 'test', model_configured: true, offline: false, parse_llm: true }
    vi.mocked(uploadSource)
      .mockRejectedValueOnce(llmRequiredError)
      .mockResolvedValueOnce(RULE_RESULT)
    confirmStub.mockResolvedValue(true)
    const { container } = renderTab()
    chooseFile(container)
    await waitFor(() => expect(uploadSource).toHaveBeenCalledTimes(2), { timeout: 1000 })
    expect(confirmStub).toHaveBeenCalledTimes(1)
    expect(confirmStub.mock.calls[0][0].title).toBe('本次解析未使用大模型')
    expect((uploadSource as Mock).mock.calls[0][3]).toBe('require_llm')
    expect((uploadSource as Mock).mock.calls[1][3]).toBe('allow_rules_fallback')
    expect(workspace.reloadProject).toHaveBeenCalled()
  })

  it('大模型正常解析时不弹出规则解析确认', async () => {
    healthState.health = { version: 'test', model_configured: true, offline: false, parse_llm: true }
    vi.mocked(uploadSource).mockResolvedValue({
      notes: ['大模型解析完成：调用 1 次，补全字段 2 项，修正字段 0 项'],
      missing_required: [],
      identity_warnings: [],
      parse_mode: 'llm',
      llm_used: true,
    })
    const { container } = renderTab()
    chooseFile(container)
    await waitFor(() => expect(uploadSource).toHaveBeenCalledTimes(1))
    expect((uploadSource as Mock).mock.calls[0][3]).toBe('require_llm')
    expect(confirmStub).not.toHaveBeenCalled()
  })

  it('删除源文件时运行期回退在删除前确认：拒绝后不删除，确认后按规则重建', async () => {
    const llmRequiredError = await readError(new Response(JSON.stringify({ detail: { code: 'LLM_REQUIRED_FAILED', message: '大模型解析未通过验收' } }), { status: 409 }))
    vi.mocked(deleteSource).mockReset()
    workspace.sources = [
      { id: 's1', filename: 'a.txt' } as never,
      { id: 's2', filename: 'b.txt' } as never,
    ]
    healthState.health = { version: 'test', model_configured: true, offline: false, parse_llm: true }
    vi.mocked(deleteSource)
      .mockRejectedValueOnce(llmRequiredError)
      .mockResolvedValueOnce(RULE_RESULT)
    confirmStub.mockResolvedValue(true)
    renderTab()
    fireEvent.click(screen.getAllByRole('button', { name: /删除并重建/ })[0])
    await waitFor(() => expect(confirmStub).toHaveBeenCalledTimes(2), { timeout: 1000 })
    expect(confirmStub.mock.calls[1][0].title).toBe('本次解析未使用大模型')
    expect(deleteSource).toHaveBeenCalledTimes(2)
    expect((deleteSource as Mock).mock.calls[0][2]).toBe('require_llm')
    expect((deleteSource as Mock).mock.calls[1][2]).toBe('allow_rules_fallback')
  })

  it('重新解析时未配置模型需要明确确认后才执行', async () => {
    workspace.sources = [
      {
        id: 's1', filename: 'tender.txt', size: 10, page_count: 1,
        parse_state: 'parsed', parse_note: '', role: 'tender', created_at: '2026-12-01T00:00:00Z',
      } as never,
    ]
    confirmStub.mockResolvedValueOnce(true).mockResolvedValueOnce(false)
    renderTab()
    fireEvent.click(screen.getAllByRole('button', { name: '重新解析' })[0])
    await waitFor(() => expect(confirmStub).toHaveBeenCalledTimes(2), { timeout: 1000 })
    expect(confirmStub.mock.calls[1][0].title).toBe('当前无法使用大模型解析')
    expect(parseProject).not.toHaveBeenCalled()
  })
  it('require_llm 失败后用户取消规则回退时不再发起写操作', async () => {
    const llmRequiredError = await readError(new Response(JSON.stringify({ detail: { code: 'LLM_REQUIRED_FAILED', message: '大模型解析未通过验收' } }), { status: 409 }))
    healthState.health = { version: 'test', model_configured: true, offline: false, parse_llm: true }
    vi.mocked(uploadSource).mockReset().mockRejectedValueOnce(llmRequiredError)
    confirmStub.mockResolvedValue(false)
    const { container } = renderTab()
    chooseFile(container)
    await waitFor(() => expect(confirmStub).toHaveBeenCalledTimes(1))
    expect(confirmStub.mock.calls[0][0].title).toBe('本次解析未使用大模型')
    expect(uploadSource).toHaveBeenCalledTimes(1)
    expect((uploadSource as Mock).mock.calls[0][3]).toBe('require_llm')
    expect(workspace.reloadProject).not.toHaveBeenCalled()
  })

  it('重解析事前同意规则回退后只执行一次 allow_rules_fallback', async () => {
    workspace.sources = [
      {
        id: 's1', filename: 'tender.txt', size: 10, page_count: 1,
        parse_state: 'parsed', parse_note: '', role: 'tender', created_at: '2026-12-01T00:00:00Z',
      } as never,
    ]
    confirmStub.mockResolvedValue(true)
    renderTab()
    fireEvent.click(screen.getAllByRole('button', { name: '重新解析' })[0])
    await waitFor(() => expect(parseProject).toHaveBeenCalledTimes(1))
    expect(confirmStub).toHaveBeenCalledTimes(2)
    expect((parseProject as Mock).mock.calls[0][1]).toBe('allow_rules_fallback')
    expect(workspace.reloadProject).toHaveBeenCalled()
  })

})
