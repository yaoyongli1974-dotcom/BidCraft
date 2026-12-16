import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { TemplateCenterPanel } from './TemplateCenterPanel'
import * as api from '../api/templateCenter'

vi.mock('../context/useToast', () => ({
  useToast: () => ({
    notify: vi.fn(),
    success: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
    warning: vi.fn(),
    dismiss: vi.fn(),
  }),
}))
vi.mock('../api/templateCenter', () => ({
  listTemplateCenter: vi.fn(),
  createTemplate: vi.fn(),
  addTemplateVersion: vi.fn(),
  updateTemplate: vi.fn(),
  deleteTemplate: vi.fn(),
  instantiateTemplate: vi.fn(),
  readFileBase64: vi.fn(),
}))

const TEMPLATE = {
  id: 't-1',
  name: '弱电施工模板',
  scope: 'enterprise',
  industry: '建筑智能化',
  review_status: 'draft',
  version: 1,
  use_count: 2,
}

describe('TemplateCenterPanel 智能模板中心', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(api.listTemplateCenter).mockResolvedValue([TEMPLATE])
    vi.mocked(api.readFileBase64).mockResolvedValue('UEsDBA==')
  })

  it('列出模板并显示状态与版本信息', async () => {
    render(<TemplateCenterPanel enterpriseId="e1" canWrite />)
    expect(await screen.findByText('弱电施工模板')).toBeTruthy()
    expect(screen.getByText(/v1/)).toBeTruthy()
    expect(screen.getByText(/使用 2 次/)).toBeTruthy()
  })

  it('上传模板传入名称、base64 与行业元数据', async () => {
    vi.mocked(api.createTemplate).mockResolvedValue({ ...TEMPLATE, id: 't-2' })
    render(<TemplateCenterPanel enterpriseId="e1" canWrite />)
    await screen.findByText('弱电施工模板')
    fireEvent.change(screen.getByLabelText('模板名称'), { target: { value: '新模板' } })
    fireEvent.change(screen.getByLabelText('行业类型'), { target: { value: '市政' } })
    const input = screen.getByLabelText('上传模板 DOCX')
    const file = new File(['docx'], 'tpl.docx')
    fireEvent.change(input, { target: { files: [file] } })
    await waitFor(() =>
      expect(api.createTemplate).toHaveBeenCalledWith(
        expect.objectContaining({
          name: '新模板',
          filename: 'tpl.docx',
          file_b64: 'UEsDBA==',
          scope: 'enterprise',
          enterprise_id: 'e1',
          meta: expect.objectContaining({ industry: '市政', enterprise_id: 'e1' }),
        }),
      ),
    )
  })

  it('发布与从模板创建项目按钮调用对应接口', async () => {
    vi.mocked(api.updateTemplate).mockResolvedValue({ ...TEMPLATE, review_status: 'published' })
    vi.mocked(api.instantiateTemplate).mockResolvedValue({ id: 'new-p' })
    const onInstanced = vi.fn()
    render(<TemplateCenterPanel enterpriseId="e1" canWrite onInstanced={onInstanced} />)
    await screen.findByText('弱电施工模板')
    fireEvent.click(screen.getByRole('button', { name: '发布' }))
    await waitFor(() =>
      expect(api.updateTemplate).toHaveBeenCalledWith('t-1', expect.objectContaining({ review_status: 'publish' })),
    )
    fireEvent.click(screen.getByRole('button', { name: '创建项目' }))
    await waitFor(() => expect(api.instantiateTemplate).toHaveBeenCalledWith('t-1', {}))
    expect(onInstanced).toHaveBeenCalledWith('new-p')
  })
})
