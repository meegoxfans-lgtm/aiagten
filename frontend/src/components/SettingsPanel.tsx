/** 首页设置面板：模型后端 / Harness 运行状态 / 开源信息 / 信号源接入。 */
import React from 'react'

interface ModelCfg {
    active: string
    model: string
    baseUrl: string
    providers: { id: string; label: string; model: string }[]
}

interface HarnessStatus {
    modelConfigured?: boolean
    queued?: number
    dailyCalls?: number
    dailyBudget?: number
    digest?: { pending?: number }
    rules?: { id: string; keywords: string[]; sources: string[] }[]
}

interface RepoStats {
    modules: number
    tests: number
    docs: number
    components: number
    readmeBytes: number
    license: string | null
    harnessDocs: string[]
    benchmarks: { id: string; label: string }[]
}

const Section: React.FC<{ title: string; children: React.ReactNode }> = ({ title, children }) => (
    <section className="settings-section">
        <h2 className="settings-section-title">{title}</h2>
        {children}
    </section>
)

const FIELDS: { key: string; label: string; secret?: boolean; placeholder?: string }[] = [
    { key: 'OUTLOOK_IMAP_USER', label: '邮箱账号', placeholder: '123456@qq.com 或 you@outlook.com' },
    { key: 'OUTLOOK_IMAP_PASS', label: '授权码 / 应用密码', secret: true, placeholder: 'QQ 邮箱填授权码，outlook 企业账号填应用密码' },
    { key: 'OUTLOOK_OAUTH_CLIENT_ID', label: 'OAuth 应用 ID（仅 outlook 个人账号需要）', placeholder: 'Azure 应用注册的 Application (client) ID' },
    { key: 'OUTLOOK_IMAP_HOST', label: 'IMAP 服务器（留空按域名自动选择）', placeholder: 'imap.qq.com / imap-mail.outlook.com' },
    { key: 'OUTLOOK_IMAP_POLL_SECONDS', label: '轮询间隔（秒）', placeholder: '30' },
]

const EmailConfig: React.FC = () => {
    const [values, setValues] = React.useState<Record<string, string>>({})
    const [loaded, setLoaded] = React.useState(false)
    const [msg, setMsg] = React.useState('')

    React.useEffect(() => {
        fetch('/api/outlook/config')
            .then(r => r.json())
            .then(d => { setValues(d.config || {}); setLoaded(true) })
            .catch(() => setLoaded(true))
    }, [])

    const save = async () => {
        setMsg('保存中…')
        try {
            const res = await fetch('/api/outlook/config', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ values }),
            })
            const data = await res.json()
            if (data.saved?.length) {
                setMsg(`已保存 ${data.saved.length} 项到 .env：${data.message}`)
                const fresh = await fetch('/api/outlook/config').then(r => r.json())
                setValues(fresh.config || {})
            } else {
                setMsg(data.message || '没有需要保存的改动')
            }
        } catch {
            setMsg('保存失败：无法连接服务')
        }
    }

    if (!loaded) return <p className="settings-hint">加载中…</p>
    return (
        <div className="settings-email-grid">
            {FIELDS.map(f => (
                <label key={f.key} className="settings-email-field">
                    <span>{f.label}</span>
                    <input
                        type={f.secret ? 'password' : 'text'}
                        value={values[f.key] || ''}
                        placeholder={f.placeholder || ''}
                        onChange={e => setValues(prev => ({ ...prev, [f.key]: e.target.value }))}
                    />
                </label>
            ))}
            <button className="settings-save-btn" onClick={save}>保存到 .env</button>
            {msg && <p className={`settings-email-msg ${msg.includes('失败') ? 'err' : ''}`}>{msg}</p>}
            <p className="settings-hint">应用密码只写本地 .env，不进代码不进日志；掩码值保存时视为未修改。</p>
        </div>
    )
}

const SettingsPanel: React.FC = () => {
    const [model, setModel] = React.useState<ModelCfg | null>(null)
    const [harness, setHarness] = React.useState<HarnessStatus | null>(null)
    const [repo, setRepo] = React.useState<RepoStats | null>(null)
    const [switching, setSwitching] = React.useState('')
    const [error, setError] = React.useState('')

    React.useEffect(() => {
        fetch('/api/model').then(r => r.json()).then(setModel).catch(() => {})
        fetch('/api/harness/status').then(r => r.json()).then(d => setHarness(d)).catch(() => {})
        fetch('/api/open-source-stats').then(r => r.json()).then(setRepo).catch(() => {})
    }, [])

    const switchModel = async (provider: string) => {
        setSwitching(provider)
        try {
            const res = await fetch('/api/model', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ provider }),
            })
            const data = await res.json()
            if (data.ok) {
                setModel(prev => prev ? { ...prev, active: provider, model: data.model } : prev)
            } else {
                setError(data.error || '切换失败')
            }
        } catch {
            setError('切换失败：无法连接服务')
        } finally {
            setSwitching('')
        }
    }

    return (
        <div className="settings-panel">
            <Section title="模型后端">
                <p className="settings-hint">
                    当前：{model?.model || '加载中'}（{model?.baseUrl || '—'}）
                </p>
                <div className="settings-provider-row">
                    {model?.providers.map(p => (
                        <button
                            key={p.id}
                            className={`settings-provider-btn ${model.active === p.id ? 'active' : ''}`}
                            onClick={() => switchModel(p.id)}
                            disabled={switching !== ''}
                            title={p.model}
                        >
                            {p.label}
                        </button>
                    ))}
                </div>
                {error && <p className="settings-error">{error}</p>}
            </Section>

            <Section title="Harness 运行状态">
                <dl className="settings-kv">
                    <div><dt>模型已配置</dt><dd>{harness?.modelConfigured ? '是' : '否（.env 缺 DEEPSEEK_API_KEY）'}</dd></div>
                    <div><dt>事件队列积压</dt><dd>{String(harness?.queued ?? '—')}</dd></div>
                    <div><dt>今日模型调用 / 预算</dt><dd>{String(harness?.dailyCalls ?? '—')} / {String(harness?.dailyBudget ?? '—')}</dd></div>
                    <div><dt>汇总池待简报</dt><dd>{String(harness?.digest?.pending ?? '—')}</dd></div>
                    <div><dt>自然语言规则</dt><dd>{String(harness?.rules?.length ?? 0)} 条</dd></div>
                </dl>
                {(harness?.rules || []).slice(0, 8).map(rule => (
                    <div key={rule.id} className="settings-rule">
                        <b>{rule.id}</b>
                        <span>关键词：{(rule.keywords || []).join('、') || '—'}</span>
                        <span>来源：{(rule.sources || []).join('、') || '全部'}</span>
                    </div>
                ))}
            </Section>

            <Section title="开源信息">
                <dl className="settings-kv">
                    <div><dt>核心模块</dt><dd>{String(repo?.modules ?? '—')} 个 .py</dd></div>
                    <div><dt>回归测试</dt><dd>{String(repo?.tests ?? '—')} 个</dd></div>
                    <div><dt>文档</dt><dd>{String(repo?.docs ?? '—')} 篇</dd></div>
                    <div><dt>前端组件</dt><dd>{String(repo?.components ?? '—')} 个</dd></div>
                    <div><dt>许可证</dt><dd>{repo?.license ? `已提供 ${repo.license}` : '未添加（开源前需补 LICENSE）'}</dd></div>
                </dl>
                <div className="settings-doc-row">
                    {(repo?.harnessDocs || []).map(doc => (
                        <a key={doc} href={`/docs/${doc}`} target="_blank" rel="noopener">{doc}</a>
                    ))}
                </div>
                <div className="settings-doc-row">
                    {(repo?.benchmarks || []).map(b => (
                        <span key={b.id} className="settings-chip">{b.label}</span>
                    ))}
                </div>
            </Section>

            <Section title="邮箱配置（outlook.com）">
                <p className="settings-hint">
                    个人 outlook.com 已禁用基础认证，走 OAuth2 设备码：
                    <a href="https://portal.azure.com/#blade/Microsoft_AAD_IAM/ActiveDirectoryMenuBlade/RegisteredApps" target="_blank" rel="noopener">portal.azure.com 注册应用</a>
                    → 记下 Application (client) ID 填入下方；运行监听脚本时会打印一次性授权码，
                    浏览器打开 microsoft.com/link 输码完成授权（只需一次，之后自动刷新令牌）。
                </p>
                <EmailConfig />
            </Section>

            <Section title="信号源接入">
                <ul className="settings-source-list">
                    <li><b>飞书私聊 / 群聊</b>：已接入（网关见「飞书」页，账号与白名单在 .env）</li>
                    <li><b>outlook.com 邮箱</b>：IMAP 轮询已实现（应用密码），配置见上方「邮箱配置」</li>
                    <li><b>合成邮箱回放</b>：scripts/outlook_mailbox_sim.py，覆盖日常/重复风暴/突发/急事</li>
                    <li><b>桌面采集</b>：harness_sensor.py（剪贴板 / 日志监听，凭据拦截）</li>
                    <li><b>外部硬件</b>：标准回放流待扩展（摄像头/语音帧生成器）</li>
                </ul>
            </Section>
        </div>
    )
}

export default SettingsPanel
