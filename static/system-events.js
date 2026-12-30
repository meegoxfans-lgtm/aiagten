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
        'signal_processed', 'worker_progress', 'candidates_ready', 'batch_processed', 'tell_now', 'digest_ready'];
    const receive = event => {
        let update;
        try { update = JSON.parse(event.data); } catch { return; }
        if (update && typeof update === 'object') onEvent(update, event.lastEventId);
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
