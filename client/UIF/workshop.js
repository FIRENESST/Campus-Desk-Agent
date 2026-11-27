import { renderMarkdown } from './markdown.mjs';

const byId = id => document.getElementById(id);
const base = '/v1/workshop/plugins';
const examples = {
  news: '查找最近一周发布的校园讲座通知，按举办时间排序，写明主题、时间和报名链接，并区分已截止的活动。',
  guide: '做一个校园向导，把我给出的起点和终点整理成分段步行路线，写清每一段的方向和距离。',
  writing: '把我贴进来的课程笔记整理成知识点、易混概念和三道自测题，只使用我提供的笔记。',
};
const state = { plugins: [], catalog: {}, selected: null, user: null, context: null, ready: false };
let generating = false;
let changing = false;
let generationAttempt;
let watch;
const previews = new Map();

function note(id, message = '', error = false) {
  const node = byId(id);
  node.textContent = message;
  node.classList.toggle('error', error);
}

function requestKey() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
}

function loginNotice(message) {
  state.ready = false;
  byId('generate').disabled = true;
  const box = byId('account-notice');
  box.hidden = false;
  const link = document.createElement('a');
  link.href = '/';
  link.textContent = '返回校园助手登录';
  box.replaceChildren(message + ' ', link);
}

async function api(path, { method = 'GET', data, key, signal } = {}) {
  const headers = {};
  if (state.context) headers['X-Website-Context'] = state.context;
  if (data !== undefined) headers['Content-Type'] = 'application/json';
  if (key) headers['Idempotency-Key'] = key;
  let response;
  try {
    response = await fetch(path, { method, headers, body: data === undefined ? undefined : JSON.stringify(data), signal });
  } catch (err) {
    if (signal?.aborted) throw err;
    throw new Error('网络连接暂时不可用，请重试。');
  }
  if (response.status === 204) return null;
  const payload = await response.json().catch(() => null);
  if (!response.ok || !payload) {
    if (response.status === 401) {
      watch?.abort();
      state.plugins = [];
      state.selected = null;
      byId('detail').hidden = true;
      renderList();
      loginNotice('请先登录当前账号。');
    }
    throw new Error(payload?.error?.message || '校园助手暂时无法处理这个请求。');
  }
  if (path === '/v1/me') state.context = response.headers.get('X-Website-Context');
  return payload;
}

function renderList() {
  const buttons = state.plugins.map(plugin => {
    const button = document.createElement('button');
    button.type = 'button';
    button.setAttribute('aria-pressed', String(plugin.id === state.selected?.id));
    const title = document.createElement('strong');
    title.textContent = plugin.name;
    const subtitle = document.createElement('small');
    subtitle.textContent = [plugin.enabled ? '已启用' : '未启用', state.catalog[plugin.manifest.mode]?.label].filter(Boolean).join(' · ');
    button.append(title, subtitle);
    button.addEventListener('click', () => {
      if (plugin.id !== state.selected?.id) selectPlugin(plugin);
      byId('plugin-title').focus();
    });
    return button;
  });
  byId('plugins').replaceChildren(...buttons);
  byId('count').textContent = String(buttons.length);
  byId('empty').hidden = buttons.length > 0;
}

function showControls() {
  const plugin = state.selected;
  if (!plugin) return;
  byId('toggle').textContent = plugin.enabled ? '停用插件' : '启用插件';
  byId('toggle').className = plugin.enabled ? 'secondary' : 'primary';
  byId('toggle').disabled = byId('remove').disabled = changing || !state.ready;
  byId('plugin-state').textContent = plugin.enabled ? '已启用' : '未启用';
  byId('use').hidden = !plugin.enabled;
  byId('use').href = '/#workshop=' + encodeURIComponent(plugin.id);
  const preview = previews.get(plugin.id);
  byId('preview').disabled = !state.ready || Boolean(preview?.busy);
  byId('cancel-run').hidden = !(preview?.busy && preview.run);
  byId('cancel-run').disabled = Boolean(preview?.cancelling);
}

function renderPreview() {
  if (!state.selected) return;
  const preview = previews.get(state.selected.id);
  note('run-status', preview?.message, preview?.error);
  byId('answer').innerHTML = preview?.answer ? renderMarkdown(preview.answer) : '';
  byId('result').hidden = !preview?.answer;
  showControls();
}

function runStorageKey(id) { return 'workshop:preview:' + state.user.id + ':' + id; }
function savedRun(id, value) {
  try {
    if (value) sessionStorage.setItem(runStorageKey(id), value);
    else if (value === null) sessionStorage.removeItem(runStorageKey(id));
    else return sessionStorage.getItem(runStorageKey(id));
  } catch { /* The running task also remains in the user's conversation history. */ }
}

function selectPlugin(plugin) {
  watch?.abort();
  if (state.selected && state.selected.id !== plugin?.id) {
    const previous = previews.get(state.selected.id) || {};
    previous.input = byId('sample').value;
    previews.set(state.selected.id, previous);
  }
  state.selected = plugin;
  byId('detail').hidden = !plugin;
  renderList();
  if (!plugin) return;
  const spec = plugin.manifest;
  byId('plugin-title').textContent = plugin.name;
  byId('description').textContent = spec.description;
  byId('instructions').textContent = spec.instructions;
  byId('detail').querySelector('details').open = false;
  const mode = state.catalog[spec.mode];
  const labels = spec.tools.length ? spec.tools.map(tool => mode?.tools[tool] || tool) : ['仅处理输入文本'];
  byId('permissions').replaceChildren(...labels.map(label => {
    const tag = document.createElement('span');
    tag.textContent = label;
    return tag;
  }));
  let preview = previews.get(plugin.id);
  const run = savedRun(plugin.id);
  if (!preview && run) {
    preview = { run, busy: true };
    previews.set(plugin.id, preview);
  }
  byId('sample').value = preview?.input ?? spec.example;
  note('manage-status');
  renderPreview();
  if (preview?.run && preview.busy) void monitor(plugin.id, preview);
}

async function monitor(id, preview) {
  watch?.abort();
  const controller = new AbortController();
  watch = controller;
  let failures = 0;
  while (!controller.signal.aborted && state.selected?.id === id) {
    try {
      const run = await api('/v1/runs/' + preview.run, { signal: controller.signal });
      if (controller.signal.aborted) return;
      failures = 0;
      if (!['queued', 'running'].includes(run.status)) {
        const answer = run.messages?.find(message => message.role === 'assistant')?.content;
        preview.answer = answer || '';
        preview.busy = false;
        preview.error = run.status === 'failed' || ['failed', 'needs_configuration'].includes(run.result_status);
        preview.message = run.status === 'cancelled' ? '已停止运行。'
          : preview.error ? (run.error_message || '本次运行未完成。')
          : run.result_status === 'completed' ? '试运行完成。' : '已返回本次试运行说明。';
        savedRun(id, null);
        renderPreview();
        return;
      }
      preview.message = preview.cancelling ? '正在停止…' : run.status === 'queued' ? '正在排队…' : '子智能体正在执行并核验结果…';
      renderPreview();
    } catch (err) {
      if (controller.signal.aborted) return;
      if (++failures >= 3) {
        preview.message = err.message + ' 可重新打开工坊查看这次试运行。';
        preview.error = true;
        preview.busy = false;
        renderPreview();
        return;
      }
    }
    await new Promise(resolve => setTimeout(resolve, 1600));
  }
}

byId('generate-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (!state.ready || generating) return;
  const brief = byId('brief').value.trim();
  if (!brief) return byId('brief').focus();
  if (generationAttempt?.brief !== brief) generationAttempt = { brief, key: requestKey() };
  generating = byId('generate').disabled = true;
  byId('generate-form').setAttribute('aria-busy', 'true');
  note('generate-status', '模型正在设计插件并校验所需工具…');
  try {
    const plugin = await api(base, { method: 'POST', data: { brief }, key: generationAttempt.key });
    state.plugins = [plugin, ...state.plugins.filter(item => item.id !== plugin.id)];
    generationAttempt = null;
    selectPlugin(plugin);
    note('generate-status', '插件已保存，可以试运行。');
    byId('plugin-title').focus();
  } catch (err) { note('generate-status', err.message, true); }
  finally {
    generating = false;
    byId('generate').disabled = !state.ready;
    byId('generate-form').removeAttribute('aria-busy');
  }
});

for (const button of document.querySelectorAll('[data-example]')) {
  button.addEventListener('click', () => {
    byId('brief').value = examples[button.dataset.example];
    byId('brief').focus();
  });
}

byId('preview-form').addEventListener('submit', async event => {
  event.preventDefault();
  const plugin = state.selected;
  const input = byId('sample').value.trim();
  if (!plugin || !state.ready || !input || previews.get(plugin.id)?.busy) return;
  const previous = previews.get(plugin.id);
  const key = previous?.pendingInput === input ? previous.key : requestKey();
  const preview = { input, key, pendingInput: input, busy: true, message: '正在提交试运行…' };
  previews.set(plugin.id, preview);
  renderPreview();
  try {
    const run = await api(base + '/' + plugin.id + '/preview', { method: 'POST', data: { query: input }, key });
    preview.pendingInput = null;
    preview.run = run.id;
    savedRun(plugin.id, run.id);
    if (plugin.id === state.selected?.id) await monitor(plugin.id, preview);
  } catch (err) {
    preview.message = err.message;
    preview.error = true;
    preview.busy = false;
    if (plugin.id === state.selected?.id) renderPreview();
  }
});

byId('cancel-run').addEventListener('click', async () => {
  const id = state.selected?.id;
  const preview = previews.get(id);
  if (!preview?.run || !preview.busy) return;
  preview.cancelling = true;
  showControls();
  try { await api('/v1/runs/' + preview.run + '/cancel', { method: 'POST' }); }
  catch (err) {
    preview.cancelling = false;
    if (state.selected?.id === id) { showControls(); note('run-status', err.message, true); }
  }
});

byId('toggle').addEventListener('click', async () => {
  const plugin = state.selected;
  if (!plugin || !state.ready || changing) return;
  changing = true;
  showControls();
  try {
    const row = await api(base + '/' + plugin.id, { method: 'PATCH', data: { enabled: !plugin.enabled } });
    Object.assign(plugin, row);
    renderList();
    if (plugin.id === state.selected?.id) note('manage-status', row.enabled ? '已启用，可以在对话中使用。' : '已停用。');
  } catch (err) { if (plugin.id === state.selected?.id) note('manage-status', err.message, true); }
  finally { changing = false; showControls(); }
});

const dialog = byId('confirm-delete');
byId('remove').addEventListener('click', () => {
  if (!state.selected || changing) return;
  byId('delete-description').textContent = '将永久删除「' + state.selected.name + '」。';
  dialog.returnValue = '';
  dialog.showModal();
});
dialog.addEventListener('close', async () => {
  const plugin = state.selected;
  if (dialog.returnValue !== 'delete' || !plugin || changing) return;
  changing = true;
  showControls();
  try {
    await api(base + '/' + plugin.id, { method: 'DELETE' });
    state.plugins = state.plugins.filter(item => item.id !== plugin.id);
    savedRun(plugin.id, null);
    if (state.selected?.id === plugin.id) selectPlugin(state.plugins[0] || null);
    else renderList();
    previews.delete(plugin.id);
    note('generate-status', '插件已删除。');
  } catch (err) { note('manage-status', err.message, true); }
  finally { changing = false; showControls(); }
});

async function initialize() {
  try {
    state.user = await api('/v1/me');
    if (state.user.campus_status && state.user.campus_status !== 'ready') {
      loginNotice('请先在校园助手完成账号资料。');
      return;
    }
    const data = await api(base);
    state.catalog = data.catalog;
    state.plugins = data.items;
    state.ready = !state.user.is_demo;
    byId('generate').disabled = !state.ready;
    if (!state.ready) loginNotice('演示账号可以浏览工坊。生成自己的插件需要正式账号。');
    selectPlugin(state.plugins[0] || null);
  } catch (err) {
    if (byId('account-notice').hidden) {
      byId('account-notice').hidden = false;
      note('account-notice', err.message + ' 刷新页面可以重试。', true);
    }
  }
}
void initialize();
