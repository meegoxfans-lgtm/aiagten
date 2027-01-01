/* Shared by /harness and the React workbench. One connection per mounted page. */
window.subscribeSystemEvents = function ({ after, onEvent, onState, onFallback }) {
    let timer;
    function stopFallback() {
        clearInterval(timer);
        timer = undefined;
    }
    function startFallback() {
        if (timer !== undefined) return;
        onState('polling');
        timer = setInterval(onFallback, 5000);
    }
    if (!window.EventSource) {
        startFallback();
        return stopFallback;
    }
    const source = new EventSource('/api/events/stream?format=named' + (after == null ? '' : '&after=' + encodeURIComponent(after)));
    const types = ['task_progress', 'drawcast_render_completed', 'event_received', 'signal_received',
        'signal_processed', 'worker_progress', 'candidates_ready', 'batch_processed', 'tell_now', 'digest_ready',
        'rpi_approval_required'];
    const receive = event => {
        let update;
        try { update = JSON.parse(event.data); } catch { return; }
        if (update && typeof update === 'object') {
            // RPI 审批事件直接渲染卡片
            if (event.type === 'rpi_approval_required' && typeof window.renderRpiApprovalCard === 'function') {
                window.renderRpiApprovalCard(update.payload || update);
                return;
            }
            // RPI 进度事件更新进度条（仅 RPI 任务）
            if (event.type === 'task_progress' && typeof window.renderRpiProgressBanner === 'function') {
                var p = update.payload || update;
                if (p.kind === 'rpi:execute' || (p.task_kind && p.task_kind.indexOf('rpi:') === 0)) {
                    window.renderRpiProgressBanner(p.task_id || p.entity_id, '', p.message || ('进度 ' + p.progress + '%'));
                }
            }
            // RPI 任务完成
            if (event.type === 'task_progress' && update.status === 'COMPLETED' && typeof window.markRpiProgressDone === 'function') {
                var pid = (update.payload || update).task_id || (update.payload || update).entity_id;
                if (pid) window.markRpiProgressDone(pid, 'COMPLETED');
            }
            onEvent(update, event.lastEventId);
        }
    };
    types.forEach(type => source.addEventListener(type, receive));
    source.onmessage = receive;
    source.onopen = () => {
        const reconnecting = timer !== undefined;
        stopFallback();
        onState('live');
        if (reconnecting) onFallback();
    };
    // Keep the same EventSource alive: the browser sends Last-Event-ID on native reconnect.
    source.onerror = startFallback;
    return () => {
        source.close();
        stopFallback();
    };
};
