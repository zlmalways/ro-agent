'use strict';

// The signed-in session owns the stream. The task page only owns rendering and scrolling.
function createTaskHistory({api, base, token, taskRow, controlKey, notifyErrors, onSummary, unauthorized}) {
  const byId = id => document.getElementById(id);
  const list = byId('history'), boundary = byId('history-boundary'), retry = byId('history-retry');
  const newer = byId('history-new'), status = byId('history-status');
  const refresh = byId('refresh-tasks'), refreshError = byId('history-refresh-error');
  const refreshLabels = {idle:'刷新', busy:'刷新中…', done:'✓ 已刷新', error:'重试'};
  let feedbackTimer;
  const pageSize = 20;
  const records = new Map(), pending = new Map(), rendered = new Map();
  let cursor = null, counts = null, listOpen = false, stream = null, reconnect = null;
  let loading = false, ready = false, pageError = false, retryMore = false, connectionError = '';
  const buffered = new Map();
  let bufferedCounts = null;
  let savedY = 0, observer = null, requestId = 0;

  function setRefreshFeedback(state, message = '') {
    clearTimeout(feedbackTimer);
    refresh.dataset.feedback = state;
    refresh.textContent = refreshLabels[state];
    refreshError.hidden = !message;
    refreshError.textContent = message;
    updateRefreshAvailability();
    if (state === 'done') feedbackTimer = setTimeout(() => setRefreshFeedback('idle'), 2000);
  }

  function updateRefreshAvailability() {
    refresh.disabled = !listOpen || !token();
    refresh.setAttribute('aria-disabled', String(refresh.disabled || refresh.dataset.feedback === 'busy'));
  }

  function atTop() { return (listOpen ? window.scrollY : savedY) < 80; }
  function order(rows) { return rows.sort((a, b) => b.queue_seq - a.queue_seq); }
  function paint() {
    if (!listOpen) return;
    updateRefreshAvailability();
    const ordered = Array.from(records.values());
    let slot = list.firstElementChild;
    for (const row of ordered) {
      const key = controlKey(row);
      let entry = rendered.get(row.task_id);
      if (!entry || entry.row !== row || entry.key !== key) {
        const el = taskRow(row);
        if (entry) {
          const focus = entry.el.contains(document.activeElement) ? document.activeElement.className : null;
          if (slot === entry.el) slot = el;
          entry.el.replaceWith(el);
          if (focus) Array.from(el.querySelectorAll('button')).find(b => b.className === focus)?.focus({preventScroll:true});
        }
        entry = {row, key, el};
        rendered.set(row.task_id, entry);
      }
      if (slot !== entry.el) list.insertBefore(entry.el, slot);
      slot = entry.el.nextElementSibling;
    }
    for (const [id, entry] of rendered) {
      if (!records.has(id)) { entry.el.remove(); rendered.delete(id); }
    }
    newer.hidden = !pending.size;
    newer.textContent = '有 ' + pending.size + ' 条新任务，回到顶部查看';
    const total = counts ? Object.values(counts).reduce((a,b) => a+b, 0) : null;
    byId('history-count').textContent = total === null ? '' : '已显示 ' + records.size + ' / ' + total;
    retry.hidden = !pageError;
    status.textContent = pageError ? '任务列表未更新。' : connectionError ? connectionError :
      loading ? '正在加载任务…' : !token() ? '请先到设置中连接工作台。' :
      !ready ? '正在连接…' : !records.size ? '当前没有任务。' : cursor === null ? '已显示全部任务' : '';
  }

  function publish() {
    paint();
    onSummary(order([...pending.values(), ...records.values()]).slice(0, pageSize), counts);
  }

  function apply(frame) {
    const previous = [];
    let sort = false;
    for (const row of frame.tasks) {
      const old = records.get(row.task_id) || pending.get(row.task_id);
      if (old && (old.turn_seq > row.turn_seq ||
          (old.turn_seq === row.turn_seq && old.version > row.version))) continue;
      if (old) previous.push(old);
      if (records.has(row.task_id)) {
        if (JSON.stringify(old) !== JSON.stringify(row)) records.set(row.task_id, row);
        if (old.queue_seq !== row.queue_seq && atTop()) sort = true;
      } else if (pending.has(row.task_id)) {
        pending.set(row.task_id, row);
      } else if (!records.size || cursor === null || row.queue_seq >= cursor) {
        if (!atTop()) pending.set(row.task_id, row);
        else { records.set(row.task_id, row); sort = true; }
      }
    }
    if (sort) reorder();
    notifyErrors(previous, frame.tasks);
    counts = frame.state_counts;
  }
  function reorder() {
    const sorted = order(Array.from(records.values()));
    records.clear();
    for (const row of sorted) records.set(row.task_id, row);
  }

  async function readPage(more = false) {
    if (!token() || loading || (more && (!listOpen || cursor === null || !ready))) return;
    const id = ++requestId;
    loading = true; pageError = false; retryMore = more; paint();
    // The cursor marks how far the reader loaded, even if a conversation moves to the top.
    const floor = records.size ? (cursor ?? 0) : Infinity;
    let before = more ? cursor : null;
    const incoming = [];
    let result;
    try {
      do {
        result = await api('/tasks?limit=' + pageSize + (before === null ? '' : '&before=' + before));
        if (id !== requestId) return;
        incoming.push(...result.tasks);
        before = result.next_before;
      } while (!more && before !== null && before > floor);
      if (!more) {
        const defer = records.size > 0 && !atTop();
        const top = Array.from(records.values()).reduce((max, row) => Math.max(max, row.queue_seq), 0);
        const old = new Map(records), held = new Set(pending.keys());
        const anchor = listOpen && defer ? Array.from(rendered.values()).find(({el}) => el.getBoundingClientRect().bottom > 0) : null;
        const anchorY = anchor?.el.getBoundingClientRect().top;
        records.clear(); pending.clear();
        for (const row of incoming) {
          const target = defer && (held.has(row.task_id) || (row.queue_seq > top && !old.has(row.task_id))) ? pending : records;
          const prior = old.get(row.task_id);
          target.set(row.task_id, prior && JSON.stringify(prior) === JSON.stringify(row) ? prior : row);
        }
        if (anchor && records.has(anchor.row.task_id)) {
          paint();
          const newY = rendered.get(anchor.row.task_id).el.getBoundingClientRect().top;
          window.scrollBy(0, newY - anchorY);
        }
      } else {
        for (const row of incoming) if (!records.has(row.task_id) && !pending.has(row.task_id)) records.set(row.task_id,row);
      }
      counts = result.state_counts; cursor = before; ready = true;
    } catch {
      if (id === requestId) {
        pageError = true;
        // A failed first read must not leave the sidebar buffering updates forever.
        if (!ready) stream?.abort();
      }
    } finally {
      if (id === requestId) {
        loading = false;
        if (!more && refresh.dataset.feedback === 'busy') {
          if (pageError) setRefreshFeedback('error', '列表刷新失败，请重试。');
          else setRefreshFeedback('done');
        } else if (!more && !pageError && refresh.dataset.feedback === 'error') {
          setRefreshFeedback('idle');
        }
        if (ready && bufferedCounts) {
          apply({tasks: Array.from(buffered.values()), state_counts: bufferedCounts});
          buffered.clear(); bufferedCounts = null;
        }
        publish();
        if (more && refresh.dataset.feedback === 'busy') {
          void readPage();
        } else if (listOpen && !pageError && cursor !== null && boundary.getBoundingClientRect().top <= innerHeight + 80) {
          requestAnimationFrame(() => { if (listOpen && ready && !pageError && boundary.getBoundingClientRect().top <= innerHeight + 80) readPage(true); });
        }
      }
    }
  }

  function disconnect() {
    clearTimeout(reconnect); reconnect = null;
    const previous = stream; stream = null; previous?.abort();
    requestId++; loading = false; buffered.clear(); bufferedCounts = null;
  }

  async function connect() {
    if (!token() || stream) return;
    disconnect();
    const ctl = new AbortController();
    stream = ctl; ready = false; pageError = false;
    let silence, unavailable = false;
    const arm = () => { clearTimeout(silence); silence = setTimeout(() => ctl.abort(), 35000); };
    try {
      arm();
      const res = await fetch(base + '/tasks/stream', {headers:{Authorization:'Bearer ' + token()},signal:ctl.signal,cache:'no-store'});
      if (stream !== ctl) return;
      if (res.status === 401) { unauthorized(); return; }
      unavailable = res.status === 404;
      if (!res.ok) throw new Error('连接失败');
      const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
      let text = '';
      while (!ctl.signal.aborted) {
        const chunk = await reader.read();
        if (stream !== ctl || chunk.done) break;
        arm(); text += chunk.value;
        let end;
        while ((end = text.indexOf('\n')) !== -1) {
          const line = text.slice(0,end); text = text.slice(end+1);
          if (!line.trim()) continue;
          const frame = JSON.parse(line);
          if (frame.type === 'ready') {
            connectionError = '';
            void readPage();
          } else if (frame.type === 'updates') {
            if (loading || !ready) {
              for (const row of frame.tasks) buffered.set(row.task_id, row);
              bufferedCounts = frame.state_counts;
            } else { apply(frame); publish(); }
          }
        }
      }
    } catch { /* Retry only while this connection still belongs to the session. */ }
    finally {
      clearTimeout(silence);
      if (stream === ctl) {
        disconnect(); connectionError = unavailable ? '当前服务尚未启用实时更新，可手动刷新。' : '实时连接中断，正在重新连接。';
        if (unavailable || (!records.size && !ready && !pageError) || refresh.dataset.feedback === 'busy') void readPage();
        paint(); if (!unavailable) reconnect = setTimeout(connect, 2500);
      }
    }
  }

  function enter() {
    if (listOpen) return;
    listOpen = true;
    paint();
    window.scrollTo(0, savedY);
    observer = new IntersectionObserver(entries => {
      if (entries.some(e => e.isIntersecting) && !pageError) void readPage(true);
    }, {rootMargin:'0px 0px 80px 0px'});
    observer.observe(boundary);
  }
  function leave() {
    if (!listOpen) return;
    savedY = window.scrollY; listOpen = false;
    observer.disconnect(); observer = null; setRefreshFeedback('idle');
  }
  function reset() {
    disconnect();
    records.clear(); pending.clear(); rendered.clear(); list.replaceChildren();
    cursor = null; counts = null; ready = false; pageError = false; connectionError = ''; savedY = 0;
    setRefreshFeedback('idle');
    paint();
  }
  window.addEventListener('offline', () => {
    if (!token()) return;
    disconnect(); ready = false;
    if (refresh.dataset.feedback === 'busy') setRefreshFeedback('error', '网络已断开。');
    connectionError = '实时连接中断，等待网络恢复。'; paint();
  });
  window.addEventListener('online', connect);
  window.addEventListener('pagehide', disconnect);
  window.addEventListener('pageshow', event => { if (event.persisted) void connect(); });
  newer.onclick = () => {
    for (const row of pending.values()) records.set(row.task_id,row);
    pending.clear(); reorder(); window.scrollTo(0,0); publish();
  };
  retry.onclick = () => readPage(retryMore);
  refresh.onclick = () => {
    if (!listOpen || !token() || refresh.dataset.feedback === 'busy') return;
    if (!navigator.onLine) { setRefreshFeedback('error', '网络已断开。'); return; }
    setRefreshFeedback('busy');
    // An active full read can confirm this click; after a pagination read, refresh the whole loaded range.
    if (loading) return;
    if (connectionError) void connect();
    else if (ready || pageError || !stream) void readPage();
  };
  return {connect, enter, leave, reset, refreshControls: paint};
}
