import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { AdminModelModal } from './AdminModelModal'
import { discoverModels, updateModel } from '../../api/compliance'
import type { ModelConfig } from '../../lib/types'

vi.mock('../../api/compliance', () => ({
  createModel: vi.fn(),
  updateModel: vi.fn(),
  discoverModels: vi.fn(),
}))

function renderCreate() {
  return render(
    <AdminModelModal
      open
      mode="create"
      initialKind="chat"
      onClose={vi.fn()}
      onSaved={vi.fn()}
    />,
  )
}

describe('AdminModelModal 获取模型参数', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('使用当前 Base URL 与密钥获取模型并填充 ID、名称、上下文长度和输出上限', async () => {
    vi.mocked(discoverModels).mockResolvedValue({
      ok: true,
      message: '已获取 2 个模型',
      models: [
        {
          id: 'qwen3:32b',
          name: 'Qwen 3 32B',
          context_length: 131072,
          max_output_tokens: 8192,
          context_length_status: 'REPORTED',
          max_output_tokens_status: 'REPORTED',
          metadata_source: 'endpoint_metadata',
          confidence: 'reported',
        },
        {
          id: 'qwen3:8b',
          name: 'Qwen 3 8B',
          context_length: 32768,
          max_output_tokens: 4096,
          context_length_status: 'REPORTED',
          max_output_tokens_status: 'REPORTED',
          metadata_source: 'endpoint_metadata',
          confidence: 'reported',
        },
      ],
    })

    renderCreate()
    fireEvent.change(screen.getByLabelText(/Base URL/), {
      target: { value: 'http://127.0.0.1:11434/v1' },
    })
    fireEvent.change(screen.getByLabelText(/API 密钥/), {
      target: { value: 'sk-test-key' },
    })
    fireEvent.click(screen.getByRole('button', { name: '获取模型参数' }))

    await waitFor(() =>
      expect(discoverModels).toHaveBeenCalledWith({
        base_url: 'http://127.0.0.1:11434/v1',
        provider: 'openai',
        kind: 'chat',
        api_key: 'sk-test-key',
      }),
    )
    expect(await screen.findByText('已获取 2 个模型')).toBeTruthy()
    expect((screen.getByLabelText('模型 ID') as HTMLInputElement).value).toBe('qwen3:32b')
    expect((screen.getByLabelText(/配置名称/) as HTMLInputElement).value).toBe('Qwen 3 32B')
    expect((screen.getByLabelText('上下文长度（tokens）') as HTMLInputElement).value).toBe(
      '131072',
    )
    expect((screen.getByLabelText('最大输出 tokens') as HTMLInputElement).value).toBe('8192')
    expect(screen.getByText(/模型 ID：qwen3:32b/)).toBeTruthy()
    expect(screen.getByText(/上下文长度：131072 tokens/)).toBeTruthy()

    fireEvent.change(screen.getByLabelText(/发现的模型/), {
      target: { value: 'qwen3:8b' },
    })
    expect((screen.getByLabelText('模型 ID') as HTMLInputElement).value).toBe('qwen3:8b')
    expect((screen.getByLabelText('上下文长度（tokens）') as HTMLInputElement).value).toBe(
      '32768',
    )
    expect((screen.getByLabelText('最大输出 tokens') as HTMLInputElement).value).toBe('4096')
  })

  it('编辑模式密钥留空时传递 config_id 以复用已保存密钥，并在保存时写入 context_length', async () => {
    vi.mocked(discoverModels).mockResolvedValue({
      ok: true,
      message: '已获取 1 个模型',
      models: [{ id: 'saved-model', name: 'Saved Model', context_length: 65536, context_length_status: 'REPORTED', max_output_tokens_status: 'UNKNOWN', metadata_source: 'endpoint_metadata', confidence: 'reported' }],
    })
    const saved: ModelConfig = {
      id: 'config-1',
      name: '',
      kind: 'chat',
      provider: 'openai',
      base_url: 'https://api.example.com/v1',
      model: 'old-model',
      options: {},
      enabled: true,
      is_default: false,
      has_api_key: true,
    }
    vi.mocked(updateModel).mockResolvedValue({ ...saved, name: 'Saved Model', model: 'saved-model' })
    const onSaved = vi.fn()

    render(
      <AdminModelModal
        open
        mode="edit"
        model={saved}
        onClose={vi.fn()}
        onSaved={onSaved}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: '获取模型参数' }))
    await waitFor(() =>
      expect(discoverModels).toHaveBeenCalledWith({
        base_url: 'https://api.example.com/v1',
        provider: 'openai',
        kind: 'chat',
        config_id: 'config-1',
      }),
    )
    expect((screen.getByLabelText(/配置名称/) as HTMLInputElement).value).toBe('Saved Model')
    fireEvent.click(screen.getByRole('button', { name: '保存修改' }))
    await waitFor(() =>
      expect(updateModel).toHaveBeenCalledWith(
        'config-1',
        expect.objectContaining({
          name: 'Saved Model',
          model: 'saved-model',
          options: expect.objectContaining({ context_length: 65536 }),
        }),
      ),
    )
    expect(onSaved).toHaveBeenCalled()
  })

  it('发现失败时显示后端返回的错误信息', async () => {
    vi.mocked(discoverModels).mockResolvedValue({
      ok: false,
      message: '鉴权失败（HTTP 401）',
      models: [],
    })
    renderCreate()
    fireEvent.change(screen.getByLabelText(/Base URL/), {
      target: { value: 'https://api.example.com/v1' },
    })
    fireEvent.click(screen.getByRole('button', { name: '获取模型参数' }))
    expect(await screen.findByText('鉴权失败（HTTP 401）')).toBeTruthy()
  })

  it('部分成功时显示 PARTIAL 提示并保留已成功模型', async () => {
    vi.mocked(discoverModels).mockResolvedValue({
      ok: true,
      status: 'PARTIAL',
      message: '已从 Ollama 获取 2 个模型；其中 1 个模型详情未获取（超时）',
      failed_model_count: 1,
      models: [
        {
          id: 'fast:1b',
          name: 'Fast 1B',
          context_length: 4096,
          max_output_tokens: null,
          context_length_status: 'REPORTED',
          max_output_tokens_status: 'UNKNOWN',
          metadata_source: 'ollama_show',
          confidence: 'reported',
        },
        {
          id: 'slow:32b',
          name: 'Slow 32B',
          context_length: null,
          max_output_tokens: null,
          context_length_status: 'UNKNOWN',
          max_output_tokens_status: 'UNKNOWN',
          metadata_source: 'ollama_metadata',
          confidence: 'unknown',
        },
      ],
    })
    renderCreate()
    fireEvent.change(screen.getByLabelText(/Base URL/), {
      target: { value: 'http://127.0.0.1:11434/v1' },
    })
    fireEvent.click(screen.getByRole('button', { name: '获取模型参数' }))
    expect(await screen.findByText(/其中 1 个模型详情未获取/)).toBeTruthy()
    expect((screen.getByLabelText('模型 ID') as HTMLInputElement).value).toBe('fast:1b')
    expect((screen.getByLabelText('上下文长度（tokens）') as HTMLInputElement).value).toBe('4096')
    fireEvent.change(screen.getByLabelText(/发现的模型/), { target: { value: 'slow:32b' } })
    expect(screen.getByText(/上下文长度：未获取到，需人工填写/)).toBeTruthy()
    expect(screen.getByText(/最大输出：未获取到，需人工填写/)).toBeTruthy()
  })

  it('发现失败或未知最大输出不会清空已有人工配置或覆盖人工值', async () => {
    const saved: ModelConfig = {
      id: 'config-2',
      name: '手工配置',
      kind: 'chat',
      provider: 'openai',
      base_url: 'https://api.example.com/v1',
      model: 'manual-model',
      max_tokens: 12345,
      options: { context_length: 54321 },
      enabled: true,
      is_default: false,
      has_api_key: true,
    }
    vi.mocked(discoverModels).mockResolvedValueOnce({
      ok: true,
      status: 'PARTIAL',
      message: '已获取 1 个模型',
      models: [
        {
          id: 'manual-model',
          name: 'Manual Model',
          context_length: null,
          max_output_tokens: null,
          context_length_status: 'AMBIGUOUS',
          max_output_tokens_status: 'UNKNOWN',
          metadata_source: 'endpoint_metadata',
          confidence: 'unknown',
        },
      ],
    })
    render(
      <AdminModelModal open mode="edit" model={saved} onClose={vi.fn()} onSaved={vi.fn()} />,
    )
    fireEvent.click(screen.getByRole('button', { name: '获取模型参数' }))
    expect(await screen.findByText(/端点返回冲突值，需人工确认/)).toBeTruthy()
    expect((screen.getByLabelText('最大输出 tokens') as HTMLInputElement).value).toBe('12345')
    // 冲突/未知值不得覆盖已有人工上下文配置。
    expect((screen.getByLabelText('上下文长度（tokens）') as HTMLInputElement).value).toBe('54321')

    vi.mocked(discoverModels).mockResolvedValueOnce({
      ok: false,
      status: 'FAILED',
      message: '未授权模型发现：外部模型未授权',
      models: [],
    })
    fireEvent.click(screen.getByRole('button', { name: '获取模型参数' }))
    expect(await screen.findByText(/未授权模型发现/)).toBeTruthy()
    expect((screen.getByLabelText('模型 ID') as HTMLInputElement).value).toBe('manual-model')
    expect((screen.getByLabelText('最大输出 tokens') as HTMLInputElement).value).toBe('12345')
    expect(screen.queryByText(/sk-/)).toBeNull()
  })
})
