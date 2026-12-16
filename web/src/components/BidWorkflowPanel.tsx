import { useEffect, useState } from 'react'
import { ListChecks } from 'lucide-react'
import {
  advanceMilestone,
  createTask,
  getMilestones,
  getTasks,
  rollbackMilestone,
  seedMilestones,
  updateTask,
} from '../api/bidWorkflow'
import { Badge } from './Badge'
import { Button } from './Button'
import { EmptyState } from './Feedback'
import { messageOf } from '../lib/http'
import { useToast } from '../context/useToast'
import type { BidMilestone, BidTask } from '../lib/types'

const MILESTONE_STATUS: Record<string, string> = {
  pending: '待开始',
  active: '进行中',
  blocked: '阻塞',
  done: '已完成',
  skipped: '已跳过',
}

const TASK_STATUS: Record<string, string> = {
  open: '待处理',
  in_progress: '进行中',
  blocked: '阻塞',
  done: '已完成',
  cancelled: '已取消',
}

/**
 * 投标里程碑与任务协作（v0.35.0 P1-04）：阶段推进受后端前置条件约束，
 * 任务状态/逾期来自服务端真实数据。
 */
export function BidWorkflowPanel({
  projectRef,
  canWrite,
}: {
  projectRef: string
  canWrite: boolean
}) {
  const toast = useToast()
  const [milestones, setMilestones] = useState<BidMilestone[]>([])
  const [tasks, setTasks] = useState<BidTask[]>([])
  const [title, setTitle] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState<string | null>(null)

  async function refresh() {
    try {
      const [ms, ts] = await Promise.all([getMilestones(projectRef), getTasks(projectRef)])
      setMilestones(ms)
      setTasks(ts)
      setError('')
    } catch {
      // 初次加载失败保持空态，不打断宿主页面
    }
  }

  useEffect(() => {
    void refresh()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectRef])

  async function handleSeed() {
    setBusy('seed')
    try {
      await seedMilestones(projectRef)
      toast.success('已初始化默认投标里程碑')
      await refresh()
    } catch (err) {
      toast.error('初始化失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  async function handleAdvance(milestone: BidMilestone) {
    setBusy(milestone.id)
    try {
      await advanceMilestone(projectRef, milestone.id, {
        updated_at: typeof milestone.updated_at === 'string' ? milestone.updated_at : undefined,
      })
      toast.success('里程碑已推进')
      await refresh()
    } catch (err) {
      toast.error('推进失败（前置条件未满足）', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  async function handleRollback(milestone: BidMilestone) {
    setBusy(milestone.id)
    try {
      await rollbackMilestone(projectRef, milestone.id, {
        reason: '人工回退阶段',
        updated_at: typeof milestone.updated_at === 'string' ? milestone.updated_at : undefined,
      })
      toast.success('里程碑已回退')
      await refresh()
    } catch (err) {
      toast.error('回退失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  async function handleCreateTask() {
    if (!title.trim()) return
    setBusy('task')
    try {
      await createTask(projectRef, { title: title.trim() })
      setTitle('')
      toast.success('任务已创建')
      await refresh()
    } catch (err) {
      toast.error('创建任务失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  async function handleTaskStatus(task: BidTask, status: string) {
    setBusy(task.id)
    try {
      await updateTask(projectRef, task.id, {
        status,
        updated_at: typeof task.updated_at === 'string' ? task.updated_at : undefined,
      })
      await refresh()
    } catch (err) {
      toast.error('更新任务失败', messageOf(err))
    } finally {
      setBusy(null)
    }
  }

  return (
    <section className="panel" aria-labelledby="bid-workflow-title">
      <div className="panel-head">
        <h3 id="bid-workflow-title">
          <ListChecks size={16} /> 投标里程碑与任务
        </h3>
        {canWrite && milestones.length === 0 && (
          <Button size="sm" variant="primary" loading={busy === 'seed'} onClick={() => void handleSeed()}>
            初始化里程碑
          </Button>
        )}
      </div>
      {error && (
        <div className="inline-error">
          {error}
        </div>
      )}
      {milestones.length === 0 ? (
        <EmptyState icon={ListChecks} title="尚未设置里程碑" description="初始化默认投标阶段：登记 → 招标分析 → 决策 → 编制 → 审核 → 交付 → 复盘。" />
      ) : (
        <ol className="milestone-list">
          {milestones.map((milestone) => (
            <li key={milestone.id} className="milestone-row">
              <div>
                <strong>{milestone.name}</strong>
                <Badge
                  tone={milestone.status === 'done' ? 'success' : milestone.status === 'blocked' ? 'danger' : 'info'}
                >
                  {MILESTONE_STATUS[milestone.status] || milestone.status}
                </Badge>
                {milestone.due_at && <span className="subtle"> · 截止 {String(milestone.due_at).slice(0, 10)}</span>}
              </div>
              {canWrite && milestone.status !== 'done' && (
                <div className="milestone-actions">
                  <Button
                    size="sm"
                    variant="primary"
                    loading={busy === milestone.id}
                    onClick={() => void handleAdvance(milestone)}
                  >
                    推进
                  </Button>
                  {milestone.status === 'active' && (
                    <Button
                      size="sm"
                      variant="ghost"
                      loading={busy === milestone.id}
                      onClick={() => void handleRollback(milestone)}
                    >
                      回退
                    </Button>
                  )}
                </div>
              )}
            </li>
          ))}
        </ol>
      )}
      <div className="task-section">
        <h4>协作任务（{tasks.length}）</h4>
        {canWrite && (
          <div className="task-create">
            <input
              aria-label="任务标题"
              placeholder="新任务标题"
              value={title}
              onChange={(event) => setTitle(event.target.value)}
            />
            <Button size="sm" variant="primary" loading={busy === 'task'} onClick={() => void handleCreateTask()}>
              添加任务
            </Button>
          </div>
        )}
        {tasks.length > 0 && (
          <ul className="task-list">
            {tasks.map((task) => (
              <li key={task.id} className="task-row">
                <span>
                  {task.title}
                  {task.overdue && <Badge tone="danger">逾期</Badge>}
                  <span className="subtle"> · {TASK_STATUS[task.status] || task.status}</span>
                </span>
                {canWrite && task.status !== 'done' && (
                  <Button size="sm" variant="ghost" loading={busy === task.id} onClick={() => void handleTaskStatus(task, 'done')}>
                    完成
                  </Button>
                )}
              </li>
            ))}
          </ul>
        )}
      </div>
    </section>
  )
}
