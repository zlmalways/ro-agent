'use strict';

function createFleetWorkflows({request, node}) {
  const el = id => document.getElementById('workflow-' + id);
  const editor = el('editor');
  const kinds = {
    move_to: {label:'移动到', arg:'location', targets:'waypoints', labels:'environment_labels', issue:'航点已失效'},
    vla_skill: {label:'调用技能', arg:'skill_id', targets:'brain_skills', labels:'capability_labels', issue:'技能已失效'}
  };
  const rotations = [
    {arg:'motion', value:'rotate_clockwise_90', label:'原地顺时针旋转 90°'},
    {arg:'motion', value:'rotate_counterclockwise_90', label:'原地逆时针旋转 90°'}
  ];
  let detail = null, draft = null, editing = -1, saving = false, writable = false;

  let changing = false, editorChoices = '';

  function actionButton(label, callback, className = 'quiet') {
    const button = node('button', label, className);
    button.type = 'button';
    button.onclick = callback;
    return button;
  }
  function choicesFor(snapshot, action) {
    const kind = kinds[action];
    if (!kind || !snapshot?.skills.includes(action) || !snapshot.allowed_actions.includes(action)) return [];
    const choices = Object.keys(snapshot[kind.targets]).map(value => ({
      arg:kind.arg, value, label:snapshot[kind.labels]?.[value] || value
    }));
    if (action === 'move_to' && snapshot.readiness?.nav_server_ready === true) choices.push(...rotations);
    return choices;
  }
  function describe(step) {
    const kind = kinds[step.action];
    if (!kind) return step.action;
    if (step.action === 'move_to' && step.args.motion) {
      const rotation = rotations.find(item => item.value === step.args.motion);
      if (rotation) return rotation.label;
    }
    const target = step.args[kind.arg];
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
    if (!next) return;
    const held = next.availability?.pending;
    const flows = next.workflows.slice();
    if (held) {
      // Keep the reserved name and steps even when another page changes the template.
      const index = flows.findIndex(flow => held.workflow_id
        ? flow.workflow_id === held.workflow_id : flow.name === held.name);
      if (index < 0) flows.unshift(held);
      else flows[index] = held;
    }
    const canEdit = current && Boolean(next.snapshot);
    writable = canEdit && Object.keys(kinds).some(k => choicesFor(next.snapshot, k).length);
    el('new').disabled = !writable;
    el('save').disabled = !writable;
    if (draft && editor.open) syncEditorChoices();
    el('status').textContent = !writable
      ? '需取得当前机器人的可用动作才能新建或保存工作流。' : flows.length ? '' : '尚未保存工作流。';
    for (const flow of flows) {
      const selected = flow === held;
      const row = node('div', '', selected ? 'workflow-row is-held' : 'workflow-row');
      const info = node('div', '');
      info.append(node('strong', flow.name));
      if (selected) info.append(node('span', ' · 已占用', 'workflow-held-label'));
      const steps = node('p', '', 'hint');
      steps.id = 'workflow-summary-' + (flow.workflow_id || flow.task_id);
      let issue = '';
      flow.steps.forEach((step, index) => {
        if (index) steps.append(' → ');
        steps.append(describe(step));
        if (canEdit && invalidStep(step)) {
          const label = step.args.motion ? '原地旋转不可用' : kinds[step.action]?.issue || '动作已失效';
          steps.append(node('span', label, 'workflow-issue'));
          if (!issue) issue = '第 ' + (index + 1) + ' 步的' + label + '，请编辑方案。';
        }
      });
      info.append(steps);
      const actions = node('div', '', 'workflow-actions');
      if (selected) renderHeldActions(actions, held, current);
      else renderTemplateActions(actions, flow, canEdit, issue, steps.id);
      row.append(info, actions);
      el('list').append(row);
    }
  }
  function renderHeldActions(actions, held, current) {
    const bindingId = detail.robot.binding_id;
    const start = actionButton('开始执行', () => updateReservation('/robots/' + encodeURIComponent(bindingId) +
      '/workflow-tasks/' + encodeURIComponent(held.task_id) + '/start', {expected_version:held.version},
      '已接受启动请求。'), '');
    start.id = 'workflow-start';
    start.disabled = !current || !held.can_start;
    start.title = held.can_start ? '' : '当前用户没有批准执行的权限。';
    const release = actionButton('取消占用', () => updateReservation('/tasks/' + encodeURIComponent(held.task_id) +
      '/cancel', {expected_version:held.version, expected_turn_id:held.task_id}, '已取消占用。'));
    release.id = 'workflow-release';
    release.disabled = !current;
    actions.append(start, release);
  }
  function renderTemplateActions(actions, flow, canEdit, issue, summaryId) {
    const {robot, availability} = detail;
    const edit = actionButton('编辑', () => open(flow));
    edit.disabled = !canEdit;
    const reason = issue || availability?.reason ||
      (!canEdit || !availability?.available ? '请刷新机器人状态。' : '');
    const use = actionButton('选用此方案', () => {
      if (reason) {el('selection-status').textContent = reason; return;}
      updateReservation('/robots/' + encodeURIComponent(robot.binding_id) + '/workflows/' +
        encodeURIComponent(flow.workflow_id) + '/reserve', {expected_version:flow.version});
    });
    use.disabled = Boolean(issue);
    use.setAttribute('aria-disabled', String(Boolean(reason)));
    if (issue) {
      use.title = issue;
      use.setAttribute('aria-describedby', summaryId);
    }
    actions.append(edit, use);
  }
  async function updateReservation(url, body, success = '') {
    if (changing) return;
    const bindingId = detail.robot.binding_id;
    const key = crypto.randomUUID();
    changing = true;
    el('selection-status').textContent = '';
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
    return Object.keys(step.args).length !== 1 || !choicesFor(detail?.snapshot, step.action)
      .some(choice => step.args[choice.arg] === choice.value);
  }
  function updateDraftValidity() {
    const index = draft.steps.findIndex(invalidStep);
    el('save').disabled = !writable || index >= 0;
    if (index >= 0) el('editor-status').textContent = '第 ' + (index + 1) + ' 步的动作已不可用，请修改或移除。';
  }
  function syncEditorChoices(initial = false) {
    const snapshot = detail?.snapshot;
    const actions = Object.keys(kinds).filter(action => choicesFor(snapshot, action).length);
    const choices = JSON.stringify(actions.map(action => [action, choicesFor(snapshot, action)]));
    if (initial || editorChoices !== choices) {
      const action = el('action').value;
      const target = selectedArgs();
      el('action').replaceChildren(...actions.map(key => new Option(kinds[key].label, key)));
      if (!initial && actions.includes(action)) el('action').value = action;
      targets(initial ? undefined : target);
      el('editor-status').textContent = !initial && target && !el('target').value
        ? '原先选择的目标已不可用，请重新选择。' : '';
      editorChoices = choices;
      drawSteps();
    }
    el('confirm').disabled = !writable || !el('target').value;
    updateDraftValidity();
  }
  function selectedArgs() {
    const option = el('target').selectedOptions[0];
    return option && {[option.dataset.arg]:option.value};
  }
  function targets(selected) {
    const action = el('action').value;
    const choices = choicesFor(detail?.snapshot, action);
    el('target-label').textContent = action === 'move_to' ? '目标地点或原地动作' : '机器人技能';
    el('target').replaceChildren(...choices.map(choice => {
      const option = new Option(choice.label, choice.value);
      option.dataset.arg = choice.arg;
      return option;
    }));
    if (selected) {
      el('target').selectedIndex = choices.findIndex(choice => selected[choice.arg] === choice.value);
    }
    el('confirm').disabled = !writable || !el('target').value;
  }
  function drawSteps() {
    el('steps').replaceChildren(...draft.steps.map((step, i) => {
      const item = node('li', describe(step));
      item.append(actionButton('修改', () => {
        editing = i;
        el('action').value = step.action;
        targets(step.args);
        drawSteps();
      }), actionButton('移除', () => {
        draft.steps.splice(i,1); editing = -1; el('editor-status').textContent = ''; drawSteps();
      }));
      return item;
    }));
    el('confirm').textContent = editing < 0 ? '确认这一步' : '确认修改第 ' + (editing + 1) + ' 步';
    updateDraftValidity();
  }
  function open(flow) {
    if (!detail || (!flow && !writable)) return;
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
    const action = el('action').value, args = selectedArgs();
    if (!action || !args) {el('editor-status').textContent = '请重新选择动作和目标。'; return;}
    const step = {action, args};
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
