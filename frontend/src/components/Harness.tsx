import { useCallback, useEffect, useState } from 'react'

type EventRow = { id: string; source: string; content: string; priority: number; status: string; created_at: number; processed_at?: number; result?: string; call_mode?: string }
type RunRow = { id: string; event_count: number; priority: number; status: string; result: string; model_calls: number; input_chars: number; created_at: number }
type Snapshot = { queued: number; dailyCalls: number; dailyBudget: number; windowSeconds: number; modelConfigured: boolean; events: EventRow[]; runs: RunRow[] }

const priorityLabel = (priority: number) => priority === 3 ? '紧急' : priority === 2 ? '普通' : '低'
const timeLabel = (seconds: number) => new Date(seconds * 1000).toLocaleTimeString()

export default function Harness() {
    const [snapshot, setSnapshot] = useState<Snapshot | null>(null)
    const [source, setSource] = useState('chat')
    const [content, setContent] = useState('')
    const [priority, setPriority] = useState(2)
    const [message, setMessage] = useState('')
    const [sending, setSending] = useState(false)

    const refresh = useCallback(async () => {
        try {
            const response = await fetch('/api/harness/status')
            if (response.ok) setSnapshot(await response.json())
        } catch { /* next refresh will retry */ }
    }, [])

    useEffect(() => {
        void refresh()
        const timer = window.setInterval(() => void refresh(), 2500)
        return () => window.clearInterval(timer)
    }, [refresh])

    const submit = async () => {
        if (!content.trim() || sending) return
        setSending(true)
        setMessage('')
        try {
            const response = await fetch('/api/harness/events', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ source, content: content.trim(), priority }) })
            const data = await response.json()
            if (!response.ok) throw new Error(data.detail || data.error || '提交失败')
            setMessage(data.duplicate ? '相同事件已存在，已抑制重复入队。' : `事件已入队，等待最多 ${data.readyAfterSeconds} 秒合并。`)
            if (!data.duplicate) setContent('')
            await refresh()
        } catch (error) { setMessage(error instanceof Error ? error.message : '提交失败') }
        finally { setSending(false) }
    }

    const processNow = async () => {
        try {
            const response = await fetch('/api/harness/process', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ force: true }) })
            const data = await response.json()
            setMessage(data.processed ? `已处理 ${data.eventCount} 条事件（${data.mode}）。` : data.reason === 'daily_model_budget_exhausted' ? '每日模型调用预算已用完，任务仍保留在队列。' : '当前没有待处理事件。')
            await refresh()
        } catch { setMessage('执行请求失败，请检查服务状态。') }
    }

    return <main className="harness-page">
        <div className="harness-heading"><div><div className="harness-eyebrow">EVENT CONTROL</div><h2>Agent Harness</h2><p>先收集和整理事件，再按优先级唤醒模型。</p></div><button className="harness-primary" onClick={processNow}>立即处理队列</button></div>
        <section className="harness-stats">
            <article><span>待处理事件</span><strong>{snapshot?.queued ?? '—'}</strong></article>
            <article><span>今日模型调用</span><strong>{snapshot ? `${snapshot.dailyCalls} / ${snapshot.dailyBudget}` : '—'}</strong></article>
            <article><span>合并等待窗口</span><strong>{snapshot ? `${snapshot.windowSeconds} 秒` : '—'}</strong></article>
            <article><span>处理模式</span><strong>{snapshot?.modelConfigured ? '模型可用' : '演示模式'}</strong></article>
        </section>
        <div className="harness-columns">
            <section className="harness-card"><div className="harness-card-title"><div><h3>投递一条事件</h3><p>连续事件会进入队列等待合并；重复内容会被抑制。</p></div></div>
                <label>来源<input value={source} onChange={event => setSource(event.target.value)} maxLength={40} placeholder="chat / email / calendar / file" /></label>
                <label>重要程度<select value={priority} onChange={event => setPriority(Number(event.target.value))}><option value={3}>紧急 · 优先处理</option><option value={2}>普通</option><option value={1}>低</option></select></label>
                <label>事件内容<textarea value={content} onChange={event => setContent(event.target.value)} maxLength={12000} rows={5} placeholder="例如：项目评审会议改到明天下午三点，请整理相关材料。" /></label>
                <div className="harness-form-footer"><span>{message || '可以连续投递多条消息，观察队列合并。'}</span><button className="harness-primary" disabled={sending || !content.trim()} onClick={submit}>{sending ? '提交中…' : '加入队列'}</button></div>
            </section>
            <section className="harness-card"><div className="harness-card-title"><div><h3>处理记录</h3><p>每批事件对应一次运行；记录模型调用和输入规模。</p></div></div>
                <div className="harness-runs">{snapshot?.runs.length ? snapshot.runs.map(run => <article key={run.id}><div className="harness-run-meta"><b>{run.status === 'processed' ? '已完成' : '失败'} · {run.event_count} 条事件</b><span>{timeLabel(run.created_at)} · 优先级 {priorityLabel(run.priority)}</span></div><p>{run.result}</p><small>{run.model_calls} 次模型调用 · {run.input_chars} 字符输入</small></article>) : <div className="harness-empty">尚无处理记录。投递事件后可在此查看结果。</div>}</div>
            </section>
        </div>
        <section className="harness-card harness-events-card"><div className="harness-card-title"><div><h3>事件队列</h3><p>高优先级先处理；到达合并窗口后自动触发。</p></div><button className="harness-quiet" onClick={() => void refresh()}>刷新</button></div>
            <div className="harness-events">{snapshot?.events.length ? snapshot.events.map(event => <article key={event.id}><div className="harness-event-line"><span className={`harness-priority p${event.priority}`}>{priorityLabel(event.priority)}</span><b>{event.source}</b><span className="harness-event-status">{event.status === 'queued' ? '排队中' : event.status === 'processing' ? '处理中' : event.status === 'processed' ? '已处理' : '失败'}</span><time>{timeLabel(event.created_at)}</time></div><p>{event.content}</p>{event.result && <details><summary>查看处理结果</summary><div>{event.result}</div></details>}</article>) : <div className="harness-empty">队列为空。可从左侧投递一条事件，或连续提交几条消息试试。</div>}</div>
        </section>
    </main>
}
