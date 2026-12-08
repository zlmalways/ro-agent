'use strict';

function createFleetWorkflows({request, node}) {
  const el = id => document.getElementById('workflow-' + id);
  const editor = el('editor');
  const kinds = {
    move_to: {label:'移动到', arg:'location', targets:'waypoints', labels:'environment_labels'},
    vla_skill: {label:'调用技能', arg:'skill_id', targets:'brain_skills', labels:'capability_labels'}
  };
  let detail = null, draft = null, editing = -1, saving = false, writable = false;

  let changing = false, editorChoices = '';

  function actionButton(label, callback) {
    const button = node('button', label, 'quiet');
    button.type = 'button';
    button.onclick = callback;
    return button;
  }
  function supported(snapshot, action) {
    return snapshot?.skills.includes(action) && snapshot.allowed_actions.includes(action)
      && Object.keys(snapshot[kinds[action].targets]).length > 0;
  }
  function describe(step) {
    const kind = kinds[step.action], target = step.args[kind.arg];
    const labels = detail?.snapshot?.[kind.labels] ||
      (step.action === 'move_to' ? detail?.environment?.entries : detail?.capability?.entries);
    return kind.label + ' · ' + (labels?.[target] || target);
  }
  function close() {
    if (editor.open) editor.close();
    draft = null;
    saving = false;
    el('controls').disabled = false;
  }
  function render(next, current) {
    if (!next || next.robot.binding_id !== detail?.robot.binding_id) {
      close(); el('selection-status').textContent = '';
    }
    detail = next;
    document.getElementById('workflows').hidden = !next;
    el('list').replaceChildren();
    el('status').textContent = '';
    const held = next?.availability?.pending;
    el('pending').hidden = !held;
    if (held) {
      el('held-name').textContent = held.name;
      el('held-steps').replaceChildren(...held.steps.map(step => node('li',describe(step))));
      el('start').disabled = !current || !held.can_start;
      el('start').title = held.can_start ? '' : '当前用户没有批准执行的权限。';
      el('start').onclick = () => updateReservation('/robots/' + encodeURIComponent(next.robot.binding_id) +
        '/workflow-tasks/' + encodeURIComponent(held.task_id) + '/start', {expected_version:held.version},
        '已接受启动请求。');
      el('release').disabled = !current;
      el('release').onclick = () => updateReservation('/tasks/' + encodeURIComponent(held.task_id) + '/cancel',
        {expected_version:held.version, expected_turn_id:held.task_id}, '已取消占用。');
    }
    if (!next) return;
    const flows = next.workflows;
    const hasTargets = Object.keys(kinds).some(k => supported(next.snapshot, k));
    writable = current && hasTargets;
    el('new').disabled = !writable;
    el('save').disabled = !writable;
    if (draft && editor.open) syncEditorChoices();
    el('status').textContent = !writable
      ? '需取得当前机器人的有效地点或技能才能编辑。' : flows.length ? '' : '尚未保存工作流。';
    for (const flow of flows) {
      const row = node('div','','workflow-row'), info = node('div','');
      info.append(node('strong', flow.name), node('p', flow.steps.map(describe).join(' → '), 'hint'));
      const edit = actionButton('编辑', () => open(flow));
      edit.disabled = !writable;
      const reason = next.availability?.reason || (!current || !next.availability?.available ? '请刷新机器人状态。' : '');
      const use = actionButton('选用此方案', () => {
        if (reason) {el('selection-status').textContent = reason; return;}
        updateReservation('/robots/' + encodeURIComponent(next.robot.binding_id) + '/workflows/' +
          encodeURIComponent(flow.workflow_id) + '/reserve', {expected_version:flow.version}, '已选用方案。');
      });
      use.setAttribute('aria-disabled', String(Boolean(reason)));
      const actions = node('div','','workflow-actions');
      actions.append(edit, use);
      row.append(info, actions);
      el('list').append(row);
    }
  }
  async function updateReservation(url, body, success) {
    if (changing) return;
    const bindingId = detail.robot.binding_id;
    const key = crypto.randomUUID();
    changing = true;
    try {
      await request(url, {method:'POST', headers:{'Content-Type':'application/json', 'Idempotency-Key':key},
        body:JSON.stringify(body)});
      if (detail?.robot.binding_id === bindingId) el('selection-status').textContent = success;
    } catch (error) {
      if (detail?.robot.binding_id === bindingId) el('selection-status').textContent =
        /[\u3400-\u9fff]/.test(error.code || '') ? error.code : error.message;
    } finally {
      changing = false;
    }
  }
  function invalidStep(step) {
    const kind = kinds[step.action];
    return !kind || !supported(detail?.snapshot, step.action)
      || !Object.hasOwn(detail.snapshot[kind.targets], step.args[kind.arg]);
  }
  function updateDraftValidity() {
    const index = draft.steps.findIndex(invalidStep);
    el('save').disabled = !writable || index >= 0;
    if (index >= 0) el('editor-status').textContent = '第 ' + (index + 1) + ' 步的地点或技能已不可用，请修改或移除。';
  }
  function syncEditorChoices(initial = false) {
    const snapshot = detail?.snapshot;
    const actions = Object.keys(kinds).filter(action => supported(snapshot, action));
    const choices = JSON.stringify(actions.map(action => {
      const kind = kinds[action];
      return [action, Object.keys(snapshot[kind.targets]).map(id => [id, snapshot[kind.labels]?.[id] || id])];
    }));
    if (initial || editorChoices !== choices) {
      const action = el('action').value;
      const target = el('target').value;
      el('action').replaceChildren(...actions.map(key => new Option(kinds[key].label, key)));
      if (!initial) el('action').value = action;
      targets(initial ? undefined : target);
      el('editor-status').textContent = !initial && target && !el('target').value
        ? '原先选择的地点或技能已不可用，请重新选择。' : '';
      editorChoices = choices;
      drawSteps();
    }
    el('confirm').disabled = !writable || !el('target').value;
    updateDraftValidity();
  }
  function targets(selected) {
    const kind = kinds[el('action').value];
    const choices = kind ? Object.keys(detail?.snapshot?.[kind.targets] || {}) : [];
    el('target-label').textContent = el('action').value === 'move_to' ? '目标地点' : '机器人技能';
    el('target').replaceChildren(...choices.map(key => new Option(detail.snapshot[kind.labels]?.[key] || key, key)));
    if (selected !== undefined) el('target').value = selected;
    el('confirm').disabled = !writable || !el('target').value;
  }
  function drawSteps() {
    el('steps').replaceChildren(...draft.steps.map((step, i) => {
      const item = node('li', describe(step));
      item.append(actionButton('修改', () => {
        editing = i;
        el('action').value = step.action;
        targets(step.args[kinds[step.action].arg]); drawSteps();
      }), actionButton('移除', () => {
        draft.steps.splice(i,1); editing = -1; el('editor-status').textContent = ''; drawSteps();
      }));
      return item;
    }));
    el('confirm').textContent = editing < 0 ? '确认这一步' : '确认修改第 ' + (editing + 1) + ' 步';
    updateDraftValidity();
  }
  function open(flow) {
    if (!writable || !detail) return;
    draft = flow ? structuredClone(flow) : {name:'', steps:[]};
    editing = -1;
    el('editor-title').textContent = flow ? '编辑工作流' : '新建工作流';
    el('robot').textContent = detail.robot.wire_robot_id + ' · ' + detail.robot.binding_id;
    el('name').value = draft.name;
    syncEditorChoices(true);
    editor.showModal();
    el('name').focus();
  }
  el('new').onclick = () => open(null);
  el('action').onchange = () => targets();
  el('target').onchange = () => { el('confirm').disabled = !writable || !el('target').value; };
  el('confirm').onclick = () => {
    const action = el('action').value, target = el('target').value;
    if (!action || !target) {el('editor-status').textContent = '请重新选择动作和目标。'; return;}
    const step = {action, args:{[kinds[action].arg]:target}};
    if (editing < 0) draft.steps.push(step); else draft.steps[editing] = step;
    editing = -1; el('editor-status').textContent = ''; drawSteps();
  };
  el('close').onclick = close;
  editor.addEventListener('cancel', event => {
    if (saving) event.preventDefault();
  });
  el('form').onsubmit = async event => {
    event.preventDefault();
    if (!draft || !writable || saving || draft.steps.some(invalidStep)) return;
    const name = el('name').value.trim(), active = draft;
    if (!name || !draft.steps.length || editing >= 0) {
      el('editor-status').textContent = !name ? '请输入工作流名称。' : editing >= 0 ? '请先确认修改的步骤。' : '请至少确认一步动作。';
      return;
    }
    saving = true;
    el('controls').disabled = true;
    const url = '/robots/' + encodeURIComponent(detail.robot.binding_id) + '/workflows';
    const body = {name, steps:draft.steps};
    if (draft.workflow_id) body.expected_version = draft.version;
    try {
      await request(draft.workflow_id ? url + '/' + encodeURIComponent(draft.workflow_id) : url, {
        method:draft.workflow_id ? 'PUT' : 'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)
      });
      if (draft !== active) return;
      close();
    } catch (error) {
      if (draft === active) el('editor-status').textContent =
        typeof error.code === 'string' && /[\u3400-\u9fff]/.test(error.code) ? error.code : error.message;
    } finally {
      if (draft === active) {saving = false; el('controls').disabled = false;}
    }
  };
  return {render};
}
