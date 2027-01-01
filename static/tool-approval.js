/* 高危执行动作「执行前确认门禁」前端卡片。
 * SSE 事件 tool_approval_required → 渲染审批卡（允许/拒绝 + 一键还原）。
 * 刷新恢复：挂载时拉 GET /api/approvals/pending 重绘未决策卡片。
 */
(function () {
    'use strict'

    // 自包含样式：不依赖宿主页面 CSS（harness.html 与 React 聊天页通用）
    if (!document.getElementById('tool-approval-style')) {
        var style = document.createElement('style')
        style.id = 'tool-approval-style'
        style.textContent = [
            '.tool-approval-stack{position:fixed;right:18px;bottom:18px;z-index:50;display:grid;gap:9px;max-width:360px}',
            '.tool-approval-card{border:1px solid var(--border,#d4cfca);border-left:3px solid var(--status-warning,#b8860b);border-radius:8px;background:var(--card,#fff);box-shadow:0 8px 28px rgba(37,47,61,.16);padding:11px 13px;font:12px/1.6 Inter,"Microsoft YaHei",sans-serif;color:var(--foreground,#252f3d)}',
            '.tool-approval-head{display:flex;align-items:center;gap:8px;margin-bottom:6px}',
            '.tool-approval-risk{flex:none;border-radius:999px;padding:1px 8px;font-size:10px;font-weight:600;background:rgba(184,134,11,.14);color:#8a6508}',
            '.tool-approval-risk.is-danger{background:rgba(189,82,53,.14);color:#a34430}',
            '.tool-approval-tool{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}',
            '.tool-approval-time{font-size:10px;color:var(--muted-foreground,#5c5752);flex:none}',
            '.tool-approval-reason{margin:0 0 6px;color:var(--muted-foreground,#5c5752);font-size:11px}',
            '.tool-approval-targets{margin:0 0 6px;font-size:11px}',
            '.tool-approval-targets code{display:block;margin-top:3px;padding:2px 6px;border-radius:4px;background:var(--muted,rgba(75,96,124,.08));font-family:monospace;font-size:10.5px;word-break:break-all}',
            '.tool-approval-preview{margin:0 0 8px;font-size:11px}',
            '.tool-approval-preview pre{max-height:120px;overflow:auto;background:var(--muted,rgba(75,96,124,.08));padding:6px 8px;border-radius:6px;font-family:monospace;font-size:10.5px;white-space:pre-wrap;word-break:break-all}',
            '.tool-approval-actions{display:flex;gap:8px;flex-wrap:wrap}',
            '.tool-approval-actions button{border:1px solid var(--border,#c9c2bc);border-radius:6px;background:var(--secondary,#eef3f8);color:var(--foreground,#252f3d);padding:5px 12px;font:inherit;font-size:11px;cursor:pointer}',
            '.tool-approval-actions button:hover{border-color:#4b607c}',
            '.tool-approval-actions button:disabled{opacity:.55;cursor:default}',
            '.btn-approve{background:#4b607c;border-color:#4b607c;color:#fff}',
            '.btn-deny{border-color:#bd5235;color:#a34430}',
            '.tool-approval-done{margin:8px 0 0;font-size:11px;font-weight:600;display:flex;align-items:center;justify-content:space-between;gap:8px}',
            '.tool-approval-done.is-ok{color:#3d7a56}',
            '.tool-approval-done.is-deny{color:#a34430}',
            '.tool-approval-done .tool-approval-dismiss{border:0;background:transparent;color:inherit;font-size:14px;cursor:pointer;line-height:1;opacity:.6}',
            '.tool-approval-done .tool-approval-dismiss:hover{opacity:1}',
        ].join('')
        document.head.appendChild(style)
    }

    var esc = function (s) {
        return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
        })
    }
    var decided = new Set()   // 已决策的 approval_id，避免重复卡片

    function cardRoot() {
        var el = document.getElementById('toolApprovalRoot')
        if (!el) {
            el = document.createElement('div')
            el.id = 'toolApprovalRoot'
            el.className = 'tool-approval-stack'
            document.body.appendChild(el)
        }
        return el
    }

    function riskLabel(level) {
        return level === 'danger' ? '高危' : '写操作'
    }

    function renderCard(payload) {
        var id = payload.approval_id
        if (!id || decided.has(id)) return
        var targets = payload.targets || []
        var preview = payload.args_preview || ''
        var root = cardRoot()
        var card = document.createElement('div')
        card.className = 'tool-approval-card'
        card.setAttribute('data-approval-id', id)
        card.innerHTML =
            '<div class="tool-approval-head">' +
              '<span class="tool-approval-risk ' + (payload.risk === 'danger' ? 'is-danger' : '') + '">' + esc(riskLabel(payload.risk)) + '</span>' +
              '<b class="tool-approval-tool">' + esc(payload.tool_name || '未知工具') + '</b>' +
              '<span class="tool-approval-time">' + new Date(payload.created_at * 1000).toLocaleTimeString() + '</span>' +
            '</div>' +
            (payload.reason ? '<p class="tool-approval-reason">' + esc(payload.reason) + '</p>' : '') +
            (targets.length
                ? '<div class="tool-approval-targets"><b>改动目标：</b>' +
                  targets.map(function (t) { return '<code>' + esc(t) + '</code>' }).join('') + '</div>'
                : '') +
            (preview ? '<details class="tool-approval-preview"><summary>参数预览</summary><pre>' + esc(preview) + '</pre></details>' : '') +
            '<div class="tool-approval-actions">' +
              '<button class="btn-approve">允许执行</button>' +
              '<button class="btn-deny">拒绝</button>' +
              (payload.snapshot_id
                  ? '<button class="btn-restore" hidden>还原快照 ' + esc(payload.snapshot_id) + '</button>'
                  : '') +
            '</div>'
        card.querySelector('.btn-approve').onclick = function () { decide(id, true) }
        card.querySelector('.btn-deny').onclick = function () { decide(id, false) }
        var restoreBtn = card.querySelector('.btn-restore')
        if (restoreBtn) {
            restoreBtn.onclick = function () { restoreSnapshot(payload.snapshot_id, restoreBtn) }
        }
        root.insertBefore(card, root.firstChild)
    }

    function decide(id, approved) {
        fetch('/api/approvals/' + encodeURIComponent(id) + '/decide', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ approved: approved, reason: approved ? '用户允许执行' : '用户拒绝执行' }),
        }).then(function (r) { return r.json() })
          .then(function (data) {
              decided.add(id)
              var card = document.querySelector('.tool-approval-card[data-approval-id="' + id + '"]')
              if (card) {
                  card.querySelectorAll('button').forEach(function (b) { b.disabled = true })
                  var note = document.createElement('p')
                  note.className = 'tool-approval-done ' + (approved ? 'is-ok' : 'is-deny')
                  note.innerHTML = (approved ? '已批准，后台继续执行。' : '已拒绝执行。') +
                    '<button class="tool-approval-dismiss" title="关闭">×</button>'
                  note.querySelector('.tool-approval-dismiss').onclick = function () { card.remove() }
                  card.querySelector('.tool-approval-actions').appendChild(note)
                  var restoreBtn = card.querySelector('.btn-restore')
                  if (restoreBtn) restoreBtn.hidden = false
                  setTimeout(function () { if (card.parentNode) card.remove() }, 8000)
              }
          })
          .catch(function () { /* 静默：SSE 侧还会收到 decided 事件 */ })
    }

    function restoreSnapshot(snapshotId, btn) {
        fetch('/api/approvals/snapshots/' + encodeURIComponent(snapshotId) + '/restore', { method: 'POST' })
            .then(function (r) { return r.json() })
            .then(function (data) {
                if (btn) {
                    btn.textContent = data.ok ? ('已还原 ' + (data.restored || 0) + ' 个文件') : ('还原失败：' + (data.error || ''))
                    btn.disabled = true
                }
            })
            .catch(function () { /* 静默 */ })
    }

    window.renderToolApprovalCard = renderCard

    // SSE 决策事件：卡片标记完成态（另一端已点击时也同步）
    window.markToolApprovalDecided = function (payload) {
        var id = payload.approval_id
        if (!id || decided.has(id)) return
        decided.add(id)
        var card = document.querySelector('.tool-approval-card[data-approval-id="' + id + '"]')
        if (!card) return
        card.querySelectorAll('button').forEach(function (b) { b.disabled = true })
        var note = document.createElement('p')
        note.className = 'tool-approval-done ' + (payload.approved ? 'is-ok' : 'is-deny')
        note.innerHTML = (payload.approved ? '已批准，后台继续执行。' : '已拒绝执行。') +
          '<button class="tool-approval-dismiss" title="关闭">×</button>'
        note.querySelector('.tool-approval-dismiss').onclick = function () { card.remove() }
        card.querySelector('.tool-approval-actions').appendChild(note)
        var restoreBtn = card.querySelector('.btn-restore')
        if (restoreBtn) restoreBtn.hidden = false
        setTimeout(function () { if (card.parentNode) card.remove() }, 8000)
    }

    // 刷新恢复：挂载时拉取未决策审批
    window.restoreToolApprovals = function () {
        fetch('/api/approvals/pending').then(function (r) { return r.json() })
            .then(function (data) {
                (data.approvals || []).forEach(function (row) {
                    renderCard({
                        approval_id: row.id,
                        session_id: row.session_id,
                        tool_name: row.tool_name,
                        args_preview: row.args_json,
                        risk: row.risk,
                        reason: row.risk === 'danger' ? '高危操作' : '写文件操作',
                        targets: JSON.parse(row.targets_json || '[]'),
                        snapshot_id: row.snapshot_id,
                        created_at: row.created_at,
                    })
                })
            })
            .catch(function () { /* 静默 */ })
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', window.restoreToolApprovals)
    } else {
        window.restoreToolApprovals()
    }
})()
