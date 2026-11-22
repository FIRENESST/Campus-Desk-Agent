const feedPath = '/v1/campus-digest/wechat';
const followingPath = `${feedPath}/following`;
const accountBatchSize = 80;
const directoryCacheMs = 60_000;
const defaultRefreshSeconds = 5;
const number = new Intl.NumberFormat('zh-CN');
const pinyin = new Intl.Collator('zh-CN-u-co-pinyin', { numeric: true, sensitivity: 'base' });
const syncTime = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit',
});
const articleDateTime = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});

function element(tag, className, text) {
  const item = document.createElement(tag);
  if (className) item.className = className;
  if (text !== undefined) item.textContent = text;
  return item;
}

function button(text, action) {
  const item = element('button', 'outline-button', text);
  item.type = 'button';
  item.addEventListener('click', action);
  return item;
}

function searchField(name, labelText, placeholder, maxLength) {
  const label = element('label', '', labelText);
  const input = element('input');
  input.name = name;
  input.type = 'search';
  input.maxLength = maxLength;
  input.placeholder = placeholder;
  label.append(input);
  return label;
}

function searchControls(controls, options, reload) {
  Object.assign(options, { title: '', account: '', offset: 0 });
  const form = element('form', 'digest-search');
  const titleField = searchField('title', '文章标题', '输入标题关键词', 200);
  const accountField = searchField('account', '公众号名称', '输入公众号名称', 120);
  const submit = element('button', 'primary-button', '搜索');
  submit.type = 'submit';
  const apply = () => {
    const fields = new FormData(form);
    const title = fields.get('title').trim();
    const account = fields.get('account').trim();
    if (title === options.title && account === options.account && !options.offset) return;
    Object.assign(options, { title, account, offset: 0 });
    reload();
  };
  const clear = button('清除', () => {
    form.reset();
    apply();
    form.elements.namedItem('title').focus();
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    apply();
  });
  const actions = element('div', 'digest-search-actions');
  actions.append(submit, clear);
  form.append(titleField, accountField, actions);
  controls.append(form);
}

function articleLink(value) {
  try {
    const url = new URL(value);
    if (['https:', 'http:'].includes(url.protocol) && !url.username && !url.password) return url.href;
  } catch { /* This source may only supply an article identifier. */ }
  return null;
}

function wechatSearch(query, article = false) {
  return `https://weixin.sogou.com/weixin?${new URLSearchParams({ type: article ? '2' : '1', query })}`;
}

function externalLink(text, href, label) {
  const link = element('a', '', text);
  link.href = href;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  if (label) link.setAttribute('aria-label', label);
  return link;
}

function articleTime(article) {
  const timestamp = article.published_at;
  if (typeof timestamp === 'string' && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(timestamp)) {
    const local = /(?:Z|[+-]\d{2}:\d{2})$/.test(timestamp) ? timestamp : `${timestamp}+08:00`;
    const date = new Date(local);
    if (Number.isFinite(date.getTime())) {
      const time = element('time', 'digest-published', `发布于 ${articleDateTime.format(date)}`);
      time.dateTime = local;
      return time;
    }
  }
  if (article.published_on) {
    const time = element('time', 'digest-published', `发布于 ${article.published_on}（仅有日期）`);
    time.dateTime = article.published_on;
    return time;
  }
  return element('span', 'digest-published', '发布时间未提供');
}

function changeFollow(account, followed, control, ui) {
  return ui.write(followingPath, { method: 'PUT', data: { account_id: account.id, followed } },
    control, followed ? `已特别关注 ${account.name}。` : `已取消特别关注 ${account.name}。`);
}

function followButton(account, followed, ui, options) {
  const control = button(followed ? '已特别关注' : '特别关注', () => {
    options.offset = 0;
    void changeFollow(account, !followed, control, ui);
  });
  control.classList.add('digest-follow-button');
  control.setAttribute('aria-pressed', String(followed));
  control.setAttribute('aria-label', `${followed ? '取消特别关注' : '特别关注'} ${account.name}`);
  return control;
}

function articleCard(article, ui, options, followingEnabled) {
  const item = element('li', 'digest-article');
  item.classList.toggle('digest-article-followed', article.followed === true);
  const meta = element('div', 'digest-article-meta');
  const publisher = element('strong', '', article.publisher || '微信公众号');
  if (article.publisher) publisher.replaceChildren(
    externalLink(article.publisher, wechatSearch(article.publisher), `查找公众号 ${article.publisher}`),
  );
  meta.append(publisher, articleTime(article));
  const title = element('h3');
  const href = articleLink(article.url);
  if (href) title.append(externalLink(article.title, href));
  else title.textContent = article.title;
  item.append(meta, title);
  if (article.excerpt) item.append(element('p', 'digest-article-excerpt', article.excerpt));
  if (article.registration_deadline) {
    item.append(element('p', 'digest-deadline', `日报提取的报名截止时间 ${article.registration_deadline}`));
  }
  const links = element('div', 'digest-article-links');
  links.append(externalLink(href ? '打开原文 ↗' : '搜索原文 ↗',
    href || wechatSearch(article.title, true), `${href ? '打开' : '搜索'}原文 ${article.title}`));
  if (followingEnabled && article.account_id && article.publisher) {
    const toggle = followButton({ id: article.account_id, name: article.publisher }, article.followed === true, ui, options);
    toggle.dataset.focusKey = `article-follow-${article.id}`;
    links.append(toggle);
  }
  item.append(links);
  return item;
}

function compareAccounts(left, right) {
  return pinyin.compare(left.name, right.name) || left.id.localeCompare(right.id);
}

async function readAccounts(request, signal) {
  const accounts = new Map();
  let offset = 0;
  while (true) {
    const page = await request(`${feedPath}/accounts?limit=${accountBatchSize}&offset=${offset}`, { signal });
    if (!Array.isArray(page?.accounts) || (page.has_more && !page.accounts.length)) {
      throw new Error('公众号名录暂时无法读取。');
    }
    for (const { id, name } of page.accounts) accounts.set(id, { id, name });
    if (!page.has_more) return [...accounts.values()].sort(compareAccounts);
    offset += page.accounts.length;
  }
}

function accountDirectory(request, options) {
  // Article searches and background refreshes share the same per-panel directory cache.
  if (!options.directoryRead || Date.now() >= options.nextDirectoryRead) {
    options.nextDirectoryRead = Infinity;
    options.directoryRead = readAccounts(request, options.panelSignal).then(accounts => {
      options.lastAccounts = accounts;
      options.nextDirectoryRead = Date.now() + directoryCacheMs;
      return { accounts, unavailable: false };
    }).catch(error => {
      if (options.panelSignal?.aborted) throw error;
      options.nextDirectoryRead = Date.now() + 15_000;
      return { accounts: options.lastAccounts || [], unavailable: true };
    });
  }
  return options.directoryRead;
}

function searchKey(text) {
  return text.normalize('NFKC').trim().toLocaleLowerCase('zh-CN');
}

function openAccountPicker(initialData, ui, options) {
  const dialog = element('dialog', 'digest-account-picker');
  const header = element('div', 'dialog-head');
  const title = element('h2', '', '添加特别关注');
  title.id = 'digest-picker-title';
  dialog.setAttribute('aria-labelledby', title.id);
  const close = button('×', () => dialog.close());
  close.className = 'icon-button digest-picker-close';
  close.setAttribute('aria-label', '关闭公众号选择窗口');
  header.append(title, close);
  const search = searchField('publisher', '搜索公众号', '输入名称关键词', 120);
  const field = search.querySelector('input');
  const result = element('p', 'digest-picker-count');
  result.setAttribute('role', 'status');
  const list = element('ul', 'digest-follow-list');
  list.setAttribute('aria-label', '可特别关注的公众号');
  const feedback = element('p', 'digest-picker-feedback');
  feedback.setAttribute('role', 'status');
  const retry = button('重新读取名录', async () => {
    retry.disabled = true;
    options.nextDirectoryRead = 0;
    await ui.reload();
    retry.disabled = false;
  });
  dialog.append(header, search, result, list, feedback, retry);

  let data = initialData;
  let choices = [];
  function filterChoices() {
    const terms = searchKey(field.value).split(/\s+/).filter(Boolean);
    let count = 0;
    for (const { row, key } of choices) {
      row.hidden = !terms.every(term => key.includes(term));
      if (!row.hidden) count++;
    }
    retry.hidden = !data.directory.unavailable;
    if (data.directory.unavailable) result.textContent = '名录更新失败，可重新读取。';
    else if (count) result.textContent = `${number.format(count)} 个公众号 · 按拼音排序`;
    else if (choices.length) result.textContent = '没有找到匹配的公众号。';
    else result.textContent = data.directory.accounts.length ? '已特别关注全部公众号。' : '暂未收录公众号。';
  }
  function visibleButtons() {
    return [...list.querySelectorAll('li:not([hidden]) button')];
  }
  function focusChoice(index) {
    const visible = visibleButtons();
    (visible[Math.min(index, visible.length - 1)] || field).focus({ preventScroll: true });
  }
  async function addAccount(account, control) {
    if (list.inert) return;
    const index = visibleButtons().indexOf(control);
    list.inert = true;
    feedback.textContent = '正在保存…';
    try {
      const saved = await changeFollow(account, true, control, ui);
      if (!dialog.open) return;
      if (saved?.followed) {
        feedback.textContent = `已特别关注 ${account.name}。`;
        if (!data.following.includes(account.id)) update({ ...data, following: [...data.following, account.id] });
      } else {
        feedback.textContent = `未能关注 ${account.name}，请重试。`;
      }
    } finally {
      list.inert = false;
      if (dialog.open && (!dialog.contains(document.activeElement) || document.activeElement === dialog)) focusChoice(index);
    }
  }
  function renderChoices() {
    const scroll = list.scrollTop;
    const active = document.activeElement;
    const activeIndex = list.contains(active) ? visibleButtons().indexOf(active) : -1;
    const followed = new Set(data.following);
    choices = data.directory.accounts.filter(account => !followed.has(account.id)).map(account => {
      const row = element('li', 'digest-follow-row');
      const add = button('特别关注', () => void addAccount(account, add));
      add.classList.add('digest-follow-button');
      add.dataset.accountId = account.id;
      add.setAttribute('aria-label', `特别关注 ${account.name}`);
      row.append(element('span', '', account.name), add);
      return { row, key: searchKey(account.name) };
    });
    list.replaceChildren(...choices.map(choice => choice.row));
    filterChoices();
    list.scrollTop = scroll;
    if (activeIndex >= 0) {
      const same = visibleButtons().find(item => item.dataset.accountId === active.dataset.accountId);
      if (same) same.focus({ preventScroll: true });
      else focusChoice(activeIndex);
    }
  }
  function update(next) {
    const changed = next.directory !== data.directory || next.following.join() !== data.following.join();
    data = next;
    if (changed) renderChoices();
  }
  field.addEventListener('input', () => {
    feedback.textContent = '';
    filterChoices();
    list.scrollTop = 0;
  });
  const dismiss = () => dialog.close();
  dialog.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !event.isComposing) {
      event.preventDefault();
      dismiss();
    }
  });
  options.panelSignal.addEventListener('abort', dismiss, { once: true });
  dialog.addEventListener('close', () => {
    options.panelSignal.removeEventListener('abort', dismiss);
    options.picker = null;
    dialog.remove();
    if (!options.panelSignal.aborted) document.getElementById('digest-add-follow')?.focus({ preventScroll: true });
  }, { once: true });
  options.picker = { update, dismiss };
  document.body.append(dialog);
  renderChoices();
  dialog.showModal();
  field.focus();
}

function renderFollowing(data, ui, options) {
  const area = element('section', 'digest-follow-directory');
  const header = element('div', 'digest-follow-toolbar');
  const heading = element('h3', '', `已特别关注（${number.format(data.following.length)}）`);
  heading.id = 'digest-follow-title';
  area.setAttribute('aria-labelledby', heading.id);
  const manage = button('添加特别关注', () => openAccountPicker(data, ui, options));
  manage.id = 'digest-add-follow';
  manage.dataset.focusKey = 'digest-follow-manager';
  manage.setAttribute('aria-haspopup', 'dialog');
  header.append(heading, manage);
  area.append(header);
  if (!data.following.length) {
    area.append(element('p', 'digest-sync', '还没有特别关注的公众号。'));
    return area;
  }
  const names = new Map(data.items.map(article => [article.account_id, article.publisher]));
  for (const account of data.directory.accounts) names.set(account.id, account.name);
  const selected = data.following.map(id => ({ id, name: names.get(id) || `公众号（${id.slice(0, 6)}）` }));
  const list = element('ul', 'digest-follow-chips');
  list.dataset.preserveScroll = 'digest-follow-chips';
  for (const account of selected.sort(compareAccounts)) {
    const chip = element('li', 'digest-follow-chip');
    const remove = button('×', () => void changeFollow(account, false, remove, ui));
    remove.className = 'digest-chip-remove';
    remove.title = `取消特别关注 ${account.name}`;
    remove.setAttribute('aria-label', remove.title);
    remove.dataset.focusKey = `unfollow-${account.id}`;
    chip.append(element('span', '', account.name), remove);
    list.append(chip);
  }
  area.append(list);
  return area;
}

function renderFeed(data, ui, options) {
  const feed = element('div', 'digest-feed');
  const updated = new Date(data.revision.updated_at);
  if (Number.isSafeInteger(data.collection_interval_seconds) && data.collection_interval_seconds > 0) {
    const { collection_interval_seconds: interval, collection_accounts_per_round: count, collection_request_gap_seconds: gap } = data;
    const every = interval === 60 ? '每分钟' : `每 ${interval / 60} 分钟`;
    const cadence = Number.isSafeInteger(count) && Number.isSafeInteger(gap)
      ? `${every}轮询 ${count} 个公众号，两次请求间隔 ${gap} 秒。` : `${every}轮询一个公众号。`;
    feed.append(element('p', 'digest-sync', cadence));
  }
  if (Number.isFinite(updated.getTime())) {
    const label = data.stale ? '上次成功更新' : '内容更新于';
    feed.append(element('p', 'digest-sync', `${label} ${syncTime.format(updated)}`));
  }
  if (data.collection_paused) {
    feed.append(element('p', 'digest-sync', '实时采集暂不可用，当前显示已缓存的文章。'));
  }
  if (data.following_enabled) {
    feed.append(renderFollowing(data, ui, options));
    options.picker?.update(data);
  } else options.picker?.dismiss();
  if (data.items.length) {
    const list = element('ul', 'digest-articles');
    list.append(...data.items.map(article => articleCard(article, ui, options, data.following_enabled)));
    feed.append(list);
  } else {
    feed.append(element('p', 'digest-empty', options.title || options.account
      ? '没有找到符合搜索条件的公众号文章。' : '校园日报暂未收录公众号文章。'));
  }
  if (options.offset || data.has_more) {
    const nav = element('div', 'digest-pagination');
    const offset = options.offset;
    const pageSize = data.page_size;
    const move = offset => {
      options.offset = offset;
      void ui.reload();
    };
    const previous = button('上一页', () => move(offset - pageSize));
    const next = button('下一页', () => move(offset + pageSize));
    previous.disabled = offset === 0;
    next.disabled = !data.has_more;
    previous.dataset.focusKey = 'digest-previous';
    next.dataset.focusKey = 'digest-next';
    nav.append(previous, element('span', '', `第 ${number.format(offset / pageSize + 1)} 页`), next);
    feed.append(nav);
  }
  return feed;
}

function pause(signal, ms) {
  return new Promise(resolve => {
    if (signal.aborted) return resolve();
    const done = () => {
      clearTimeout(timer);
      signal.removeEventListener('abort', done);
      resolve();
    };
    const timer = setTimeout(done, ms);
    signal.addEventListener('abort', done, { once: true });
  });
}

async function subscribe(request, options, reload, signal) {
  let retry = 1000;
  while (!signal.aborted) {
    try {
      const stream = await request(`${feedPath}/events`, { events: true, signal });
      let buffer = '';
      for await (const chunk of stream.pipeThrough(new TextDecoderStream())) {
        buffer += chunk;
        let end;
        while ((end = buffer.indexOf('\n\n')) >= 0) {
          const event = buffer.slice(0, end);
          buffer = buffer.slice(end + 2);
          const match = /^data: (\d+)$/.exec(event);
          if (!match || signal.aborted) continue;
          retry = 1000;
          const version = Number(match[1]);
          if (version !== options.version && (version || options.version !== undefined)) void reload();
        }
        if (buffer.length > 1024) throw new Error('校园日报更新消息无效。');
      }
    } catch (error) {
      if (error.status === 401 || error.status === 403) return;
    }
    await pause(signal, retry);
    retry = Math.min(retry * 2, 15_000);
  }
}

export const wechatPanel = {
  title: '公众号总成',
  intro: '按公众号或文章标题搜索，发布时间为北京时间。',
  controls: searchControls,
  controlsInline: true,
  poll: options => (options.refreshSeconds ?? defaultRefreshSeconds) * 1000,
  async load(request, options, signal) {
    const query = new URLSearchParams({ offset: options.offset });
    if (options.account) query.set('account', options.account);
    if (options.title) query.set('title', options.title);
    const [data, directory] = await Promise.all([
      request(`${followingPath}?${query}`, { signal }),
      accountDirectory(request, options),
    ]);
    if (!data?.revision || !Number.isSafeInteger(data.revision.version) || !Array.isArray(data.items) ||
        !Array.isArray(data.following) ||
        !Number.isSafeInteger(data.page_size) || data.page_size < 1) {
      throw new Error('无法读取公众号文章，请刷新。');
    }
    if (!signal.aborted) {
      options.version = data.revision.version;
      options.refreshSeconds = Number.isSafeInteger(data.refresh_seconds) && data.refresh_seconds > 0
        ? data.refresh_seconds : defaultRefreshSeconds;
    }
    return { ...data, directory };
  },
  render: renderFeed,
  subscribe,
};
