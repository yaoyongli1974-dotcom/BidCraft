import { useEffect, useState } from 'react'
import { Compass } from 'lucide-react'
import { getAuthoringModes } from '../api/authoring'
import { generateOutline } from '../api/generation'
import { Badge } from './Badge'
import { Button } from './Button'
import { messageOf } from '../lib/http'
import { useToast } from '../context/useToast'
import type { AuthoringMode, AuthoringModesPayload } from '../lib/types'

const FALLBACK_MODES: AuthoringMode[] = [
  { id: 'quick', title: '快速编制', description: '根据采购需求与项目事实快速生成大纲与正文。' },
  { id: 'scoring-driven', title: '评分驱动编制', description: '围绕评分点组织章节，优先保障高分值响应。' },
  { id: 'custom', title: '定制编制', description: '自定义章节名称、字数、技术重点与约束条件。' },
  { id: 'history', title: '历史方案辅助', description: '从企业知识资产推荐可复用方案与案例（仅参考，不替代事实）。' },
]

/**
 * 多模式 AI 方案编制入口（v0.35.0 P1-01）：展示模式说明、需求完整度、
 * 推荐章节结构，并复用既有大纲生成接口（事实/评分/预算门禁不变）。
 */
export function AuthoringModesPanel({
  projectRef,
  canWrite,
  words = 30000,
  onGenerated,
}: {
  projectRef: string
  canWrite: boolean
  words?: number
  onGenerated?: () => void
}) {
  const toast = useToast()
  const [payload, setPayload] = useState<AuthoringModesPayload | null>(null)
  const [mode, setMode] = useState('quick')
  const [customText, setCustomText] = useState('')
  const [instructions, setInstructions] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    let cancelled = false
    void (async () => {
      try {
        const data = await getAuthoringModes(projectRef)
        if (!cancelled) {
          setPayload(data)
          if (data.mode && data.mode !== 'auto') setMode(data.mode)
        }
      } catch {
        // 初次加载失败保持空态，不打断宿主页面
      }
    })()
    return () => {
      cancelled = true
    }
  }, [projectRef])

  const modes: AuthoringMode[] = payload?.modes?.length ? payload.modes : FALLBACK_MODES
  const active = modes.find((item) => item.id === mode)
  const readiness = payload?.readiness
  const missing = readiness?.missing_required || []

  async function handleGenerate() {
    if (!canWrite) return
    setBusy(true)
    setError('')
    try {
      const custom_chapters = customText
        .split('\n')
        .map((line) => line.trim())
        .filter(Boolean)
        .map((line) => ({ heading: line }))
      await generateOutline(projectRef, mode, words, {
        custom_chapters: mode === 'custom' && custom_chapters.length ? custom_chapters : undefined,
        instructions: instructions.trim() || undefined,
      })
      toast.success('已按所选模式生成大纲', active?.title || mode)
      onGenerated?.()
      setPayload(await getAuthoringModes(projectRef))
    } catch (err) {
      const message = messageOf(err)
      setError(message)
      toast.error('生成失败', message)
    } finally {
      setBusy(false)
    }
  }

  const fallbackReady = !payload || (payload.current_chapters || 0) > 0

  return (
    <section className="panel authoring-modes" aria-labelledby="authoring-modes-title">
      <div className="panel-head">
        <h3 id="authoring-modes-title">
          <Compass size={16} /> AI 方案编制模式
        </h3>
        {readiness && (
          <Badge tone={readiness.ready ? 'success' : 'warn'}>
            {readiness.ready ? '需求与事实已就绪' : '需求完整度不足'}
          </Badge>
        )}
      </div>
      {error && (
        <div className="inline-error">
          {error}
        </div>
      )}
      {missing.length > 0 && (
        <p className="subtle">
          尚缺必填事实：{missing.slice(0, 5).map((item) => item.label || item.key).join('、')}
        </p>
      )}
      <div className="authoring-mode-list" role="radiogroup" aria-label="编制模式">
        {modes.map((item) => (
          <button
            key={item.id}
            type="button"
            role="radio"
            aria-checked={mode === item.id}
            className={`authoring-mode${mode === item.id ? ' is-active' : ''}`}
            onClick={() => setMode(item.id)}
          >
            <strong>{item.title}</strong>
            <span className="subtle">{item.description}</span>
            {(item.hints || []).map((hint) => (
              <span key={hint} className="authoring-hint">
                {hint}
              </span>
            ))}
          </button>
        ))}
      </div>
      {active?.recommended_structure && active.recommended_structure.length > 0 && (
        <div className="authoring-structure">
          <span className="subtle">推荐章节结构（{active.recommended_structure.length} 章）：</span>
          <ol>
            {active.recommended_structure.map((row, index) => (
              <li key={String(row.id || row.heading || index)}>
                {String(row.heading || row.title || row.label || '')}
              </li>
            ))}
          </ol>
        </div>
      )}
      {mode === 'custom' && (
        <div className="authoring-custom">
          <label>
            自定义章节（每行一个章节名）
            <textarea
              rows={4}
              value={customText}
              aria-label="自定义章节列表"
              onChange={(event) => setCustomText(event.target.value)}
            />
          </label>
          <label>
            编制要求 / 技术重点 / 约束条件
            <textarea
              rows={2}
              value={instructions}
              aria-label="编制要求"
              onChange={(event) => setInstructions(event.target.value)}
            />
          </label>
        </div>
      )}
      {canWrite && (
        <div className="authoring-actions">
          <Button
            variant="primary"
            size="sm"
            loading={busy}
            disabled={mode === 'custom' && !customText.trim()}
            onClick={() => void handleGenerate()}
          >
            按「{active?.title || mode}」生成大纲
          </Button>
          {!fallbackReady && (
            <span className="subtle">当前尚无章节；生成将沿用既有事实台账与生成预算。</span>
          )}
        </div>
      )}
    </section>
  )
}
