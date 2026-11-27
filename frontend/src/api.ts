import type { Run } from './types'

const base = import.meta.env.VITE_API_BASE ?? ''

export async function api<T>(path: string, options: RequestInit = {}): Promise<T> {
  const response = await fetch(base + '/api' + path, {
    ...options,
    headers: { 'Content-Type': 'application/json', ...options.headers },
  })
  if (!response.ok) {
    const payload = await response.json().catch(() => null)
    const detail = payload?.detail
    throw new Error(typeof detail === 'string' ? detail : detail ? JSON.stringify(detail) : `请求失败 (${response.status})`)
  }
  return response.json() as Promise<T>
}

export const post = <T>(path: string, value?: unknown) => api<T>(path, { method: 'POST', body: value === undefined ? undefined : JSON.stringify(value) })
export const downloadUrl = (id: string, filename = 'dataset.zip') => base + `/api/datasets/${encodeURIComponent(id)}/download?filename=${encodeURIComponent(filename)}`
export const topicSkillUrl = () => base + '/api/topic-skill/download'

export function number(value: number | undefined): string {
  return (value ?? 0).toLocaleString('en-US')
}
export function date(value: string): string {
  return new Intl.DateTimeFormat('zh-CN', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }).format(new Date(value))
}
export function duration(value: number | undefined): string {
  const seconds = Math.floor(value ?? 0)
  return seconds < 60 ? `${seconds} 秒` : `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`
}

export function runErrorMessage(error: string | null | undefined, run?: Run): string {
  if (error !== 'Candidate budget reached before target') return error ?? ''
  const attempted = run?.cursor?.candidate
  const limit = run?.request.budget.max_candidates
  const basis = run?.request.target_basis === 'usable' ? '可用题目' : run?.request.research_mode === 'integrative' ? '综合题' : '核心题'
  const completed = run?.request.target_basis === 'usable'
    ? (run.counts?.core ?? 0) + (run.counts?.incidental ?? 0)
    : run?.request.research_mode === 'integrative' ? run.counts?.integrative : run?.counts?.core
  const progress = attempted !== undefined && limit !== undefined && completed !== undefined
    ? `（${attempted}/${limit} 次，max_candidates）；${basis}目标 ${completed}/${run?.request.target_count} 道。`
    : '（max_candidates）。'
  return `候选问题尝试上限已用尽${progress}可在任务详情的「调整恢复预算」中提高「候选数」后恢复。`
}
export const statusNames: Record<string, string> = { queued: '等待开始', running: '研究中', waiting_topics: '等待导入方向', pausing: '正在暂停', paused: '已暂停', completed: '已完成', completed_with_gaps: '研究已结束', budget_exhausted: '预算已用尽', failed: '运行中断', succeeded: '成功', empty: '无返回结果', unavailable: '来源不可用', indeterminate: '状态待确认', skipped: '条件未满足', accepted: '轨迹可用', unverified: '待确认', non_core: '非核心', invalid_reference: '引用无效' }
export const phaseNames: Record<string, string> = { select_scopes: '自动选择研究范围', research: '研究与规划', execute: '检索执行', compose: '构造问题', replay: '公开输入回放', audit: '轨迹检查', review: '答案轻量检查', translate: '中文翻译', next: '整理样本' }
export const collectionNames: Record<string, string> = { integrative: '其中综合题', core: '多步核心', auxiliary: '辅助样本', incidental: '非核心简单题', diagnostic: '诊断记录' }
export const capabilityName = (value: string): string => ({ 'graph.resolve': '实体定位', 'graph.neighbors': '邻居查询', 'graph.relations': '关系查询', 'graph.common_neighbors': '共同对象', 'graph.paths': '路径查询', 'external.documents.search': '文献与网页检索', 'external.documents.read': '读取材料', 'external.records.search': '结构化检索', 'external.records.lookup': '读取记录', 'external.references.expand': '关联与引用扩展', 'external.documents.locate': '定位片段', 'knowledge_base.documents.search': '知识库检索', 'knowledge_base.documents.read': '读取知识片段', 'context.read': '材料回读', 'context.search': '检索工作记忆' }[value] ?? value)
