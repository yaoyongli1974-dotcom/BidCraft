import { afterEach, describe, expect, it, vi } from 'vitest'
import { deleteSource } from './project'

function jsonFetch(payload: unknown) {
  const mock = vi.fn(
    async (_input: string, _init?: RequestInit) =>
      new Response(JSON.stringify(payload), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
  )
  vi.stubGlobal('fetch', mock)
  return mock
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('招标文件删除接口', () => {
  it('调用 DELETE 并透传后端的台账与提示', async () => {
    const mock = jsonFetch({
      deleted: true,
      identity_warnings: ['编号不一致'],
    })
    const result = await deleteSource('p 1', 'src-1')
    expect(mock.mock.calls[0][0]).toBe('/projects/p%201/sources/src-1')
    expect(mock.mock.calls[0][1]).toMatchObject({ method: 'DELETE' })
    expect(result.identity_warnings).toEqual(['编号不一致'])
  })
})
