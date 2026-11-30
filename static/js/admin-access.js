'use strict';

const createDialog = document.getElementById('admin-create-dialog');
if (createDialog) {
  const createButton = document.getElementById('admin-create-open');
  const passwordField = document.getElementById('admin-create-password');
  const showPassword = document.getElementById('admin-toggle-password');

  createButton.addEventListener('click', () => createDialog.showModal());

  for (const button of createDialog.querySelectorAll('[data-close-create]')) {
    button.addEventListener('click', () => createDialog.close());
  }

  showPassword.addEventListener('change', () => {
    passwordField.type = showPassword.checked ? 'text' : 'password';
  });

  createDialog.addEventListener('close', () => {
    passwordField.value = '';
    passwordField.type = 'password';
    showPassword.checked = false;
    createButton.focus();
  });

  if (createDialog.hasAttribute('data-open')) createDialog.showModal();
}

const snapshot = document.getElementById('admin-editor-data');
if (snapshot) {
  initializePermissionEditor(snapshot);
} else {
  for (const row of document.querySelectorAll('[data-project-row]')) {
    const accessControl = row.querySelector('[data-project-access]');
    accessControl.addEventListener('change', () => updateOptions(row, accessControl.checked));
    updateOptions(row, accessControl.checked);
  }
}

function updateOptions(row, enabled) {
  for (const control of row.querySelectorAll('[data-project-option]')) control.disabled = !enabled;
}

function initializePermissionEditor(source) {
  const data = JSON.parse(source.textContent);
  const accounts = new Map(data.accounts.map(account => [account.id, account]));
  const projects = data.projects;
  const pending = new Map();
  const conflicts = new Map();
  const errors = new Map();
  const levels = {none: '不开放', read: '只读', manage: '可管理'};
  const defaults = {terms_access: 'none', memory_access: 'none', can_edit_prompts: false};
  const adminGrant = {terms_access: 'manage', memory_access: 'manage', can_edit_prompts: true};
  const index = new URL(source.dataset.indexUrl, location.href);
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const get = id => document.getElementById(id);
  const list = get('admin-user-list');
  const emptyList = get('admin-users-empty');
  const query = get('admin-user-query');
  const selectedHeading = get('admin-selected-heading');
  const selectedEmail = get('admin-detail-title').querySelector('bdi');
  const selectedAvatar = get('admin-selected-avatar');
  const selectedRole = get('admin-selected-role');
  const overview = get('admin-overview');
  const adminOverview = get('admin-all-projects');
  const overviewTitle = get('admin-overview-title');
  const emptyProjects = get('admin-projects-empty');
  const emptySelection = get('admin-selected-empty');
  const editor = get('admin-permission-editor');
  const form = editor?.querySelector('form');
  const problem = get('admin-editor-problem');
  const problemMessage = get('admin-editor-message');
  const conflictActions = get('admin-conflict-actions');
  const useLatest = get('admin-use-latest');
  const keepChanges = get('admin-keep-changes');
  const footer = get('admin-batch-actions');
  const pendingCount = get('admin-pending-count');
  const feedback = get('admin-save-feedback');
  const discardButton = get('admin-discard-all');
  const saveButton = get('admin-save-all');
  const saveLabel = saveButton.textContent;
  const controls = new Map();
  const overviewRows = new Map();
  let selected = accounts.has(data.selected_id) ? data.selected_id : null;
  let saving = false;
  let leaveGuardActive = false;

  for (const project of projects) {
    const row = form.querySelector(`[data-project-row="${CSS.escape(project.id)}"]`);
    controls.set(project.key, {
      row,
      use: form.elements.namedItem('use_' + project.id),
      terms: form.elements.namedItem('terms_' + project.id),
      memory: form.elements.namedItem('memory_' + project.id),
      prompts: form.elements.namedItem('prompt_' + project.id),
    });
    const overviewRow = overview.querySelector(`[data-overview-project="${CSS.escape(project.id)}"]`);
    overviewRows.set(project.key, {row: overviewRow, summary: overviewRow.querySelector('[data-project-summary]')});
  }

  if (form) {
    get('admin-single-save-actions').hidden = true;
    form.addEventListener('submit', event => event.preventDefault());
    form.addEventListener('change', () => {
      if (saving || !selected) return;
      const desired = {};
      for (const project of projects) {
        const fields = controls.get(project.key);
        updateOptions(fields.row, fields.use.checked);
        if (fields.use.checked) {
          desired[project.key] = {
            terms_access: fields.terms?.value ?? 'none',
            memory_access: fields.memory?.value ?? 'none',
            can_edit_prompts: fields.prompts.checked,
          };
        }
      }
      remember(desired);
      errors.delete(selected);
      feedback.textContent = '';
      renderOverview(accounts.get(selected), desired);
      renderProblem();
      renderQueue();
    });
  }

  function sameGrant(left, right) {
    if (!left || !right) return !left && !right;
    return Object.keys(defaults).every(key => left[key] === right[key]);
  }

  function remember(desired) {
    const account = accounts.get(selected);
    const base = account.permissions ?? {};
    const changed = projects.some(({key}) => !sameGrant(desired[key], base[key]));
    if (changed || conflicts.has(selected)) pending.set(selected, desired);
    else pending.delete(selected);
  }

  function leaveGuard(event) {
    event.preventDefault();
    event.returnValue = '';
  }

  function userURL(id) {
    const url = new URL(index);
    if (id) url.searchParams.set('user', id);
    const filter = query.value.trim();
    if (filter) url.searchParams.set('q', filter);
    return url;
  }

  function element(tag, className, content) {
    const node = document.createElement(tag);
    node.className = className;
    if (content) node.textContent = content;
    return node;
  }

  const entries = data.accounts.map(account => {
    const row = document.createElement('li');
    const link = element('a', 'admin-user');
    link.href = userURL(account.id);
    const avatar = element('span', 'admin-avatar', account.email.slice(0, 1).toUpperCase());
    avatar.setAttribute('aria-hidden', 'true');
    const identity = element('span', 'admin-identity');
    const marker = element('span', 'small admin-account-state');
    identity.append(element('bdi', '', account.email),
      element('span', 'small muted', account.is_admin ? '管理员' : '普通用户'), marker);
    link.append(avatar, identity);
    row.append(link);
    link.addEventListener('click', event => {
      if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      selectUser(account.id);
      history.replaceState(null, '', userURL(selected));
    });
    return {id: account.id, row, link, marker, folded: account.email.toLowerCase()};
  });
  list.replaceChildren(...entries.map(({row}) => row));

  function filterUsers() {
    const filter = query.value.trim().toLowerCase();
    let first = null;
    let showSelected = false;
    for (const entry of entries) {
      const match = entry.folded.includes(filter);
      entry.row.hidden = !match;
      entry.link.href = userURL(entry.id);
      if (match) {
        first ??= entry.id;
        if (entry.id === selected) showSelected = true;
      }
    }
    list.hidden = first === null;
    emptyList.hidden = first !== null;
    emptyList.textContent = filter ? '没有找到匹配的账号。' : '暂无团队账号。';
    if (!showSelected) selectUser(first);
  }

  function selectUser(id) {
    selected = id;
    renderSelected();
    renderQueue();
  }

  function description(project, value) {
    const parts = ['翻译'];
    if (!project.direct && value.terms_access !== 'none') parts.push('术语库' + levels[value.terms_access]);
    if (!project.direct && value.memory_access !== 'none') parts.push('历史翻译' + levels[value.memory_access]);
    if (value.can_edit_prompts) parts.push('可改提示词');
    return parts.length === 1 ? '仅翻译' : parts.join(' · ');
  }

  function renderOverview(account, grants) {
    let any = false;
    for (const project of projects) {
      const {row, summary} = overviewRows.get(project.key);
      const value = account.is_admin ? adminGrant : grants[project.key];
      row.hidden = !value;
      if (value) {
        summary.textContent = description(project, value);
        any = true;
      }
    }
    emptyProjects.hidden = any;
    emptyProjects.textContent = pending.has(account.id) ? '待保存的修改将取消所有项目权限。' : '暂无已授权项目。';
    overviewTitle.textContent = pending.has(account.id) ? '修改后可访问的项目' : '已授权项目';
  }

  function renderProblem() {
    const conflict = conflicts.get(selected);
    const message = conflict ? '这个账号的权限在页面加载后已被修改。请先选择如何处理。' : errors.get(selected);
    problem.hidden = !message;
    problemMessage.textContent = message || '';
    conflictActions.hidden = !conflict;
    useLatest.disabled = saving;
    keepChanges.disabled = saving;
  }

  function renderSelected() {
    const account = accounts.get(selected);
    selectedHeading.hidden = !account;
    emptySelection.hidden = Boolean(account);
    overview.hidden = !account;
    if (editor) editor.hidden = !account || account.is_admin;
    renderProblem();
    if (!account) return;
    selectedEmail.textContent = account.email;
    selectedAvatar.textContent = account.email.slice(0, 1).toUpperCase();
    selectedRole.textContent = account.is_admin ? '管理员' : '普通用户';
    adminOverview.hidden = !account.is_admin || !projects.length;
    const grants = pending.get(selected) ?? account.permissions ?? {};
    renderOverview(account, grants);
    if (!form || account.is_admin) return;
    for (const [key, fields] of controls) {
      const grant = grants[key];
      const value = grant ?? account.permissions?.[key] ?? defaults;
      fields.use.checked = Boolean(grant);
      fields.use.disabled = saving;
      if (fields.terms) fields.terms.value = value.terms_access;
      if (fields.memory) fields.memory.value = value.memory_access;
      fields.prompts.checked = value.can_edit_prompts;
      updateOptions(fields.row, !saving && Boolean(grant));
    }
  }

  function renderQueue() {
    for (const {id, link, marker} of entries) {
      if (id === selected) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
      marker.textContent = conflicts.has(id) ? '有冲突' : errors.has(id) ? '保存失败' : pending.has(id) ? '未保存' : '';
    }
    const count = pending.size;
    const conflictCount = conflicts.size;
    pendingCount.textContent = count
      ? `${count} 位同事有未保存的修改${conflictCount ? `，${conflictCount} 位有冲突` : ''}`
      : '暂无未保存的修改';
    discardButton.disabled = saving || !count;
    saveButton.disabled = saving || count === conflictCount;
    saveButton.textContent = saving ? '正在保存…' : saveLabel;
    if (Boolean(count) !== leaveGuardActive) {
      leaveGuardActive = Boolean(count);
      if (leaveGuardActive) window.addEventListener('beforeunload', leaveGuard);
      else window.removeEventListener('beforeunload', leaveGuard);
    }
  }

  function reconcileConflict(keep) {
    const conflict = conflicts.get(selected);
    if (!conflict) return;
    const account = accounts.get(selected);
    const saved = conflict.current ?? {};
    const old = account.permissions ?? {};
    const edited = pending.get(selected);
    account.permissions = conflict.current;
    conflicts.delete(selected);
    errors.delete(selected);
    if (keep) {
      const rebased = {};
      for (const {key} of projects) {
        if (sameGrant(edited[key], old[key])) {
          if (saved[key]) rebased[key] = saved[key];
        } else if (edited[key]) {
          rebased[key] = {...edited[key]};
          if (old[key] && saved[key]) {
            for (const field of Object.keys(defaults)) {
              if (edited[key][field] === old[key][field]) rebased[key][field] = saved[key][field];
            }
          }
        }
      }
      remember(rebased);
      feedback.textContent = '已合并最新权限，请检查并保存。';
    } else {
      pending.delete(selected);
      feedback.textContent = '已载入最新权限。';
    }
    renderSelected();
    renderQueue();
  }

  async function saveAll() {
    if (saving) return;
    const changes = [...pending].filter(([id]) => !conflicts.has(id)).map(([id, grants]) => ({
      user_id: id,
      before: accounts.get(id).permissions,
      grants,
    }));
    if (!changes.length) return;
    saving = true;
    feedback.textContent = '';
    renderSelected();
    renderQueue();
    try {
      const response = await fetch(source.dataset.saveUrl, {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
        body: JSON.stringify({changes}),
      });
      const body = await response.json().catch(() => null);
      if (!response.ok || !Array.isArray(body?.results)) {
        feedback.textContent = body?.error || '保存未完成，请重试。';
        return;
      }
      const results = new Map(body.results.map(result => [result.user_id, result]));
      let saved = 0;
      for (const {user_id: id, grants} of changes) {
        const result = results.get(id);
        errors.delete(id);
        if (result?.status === 'saved') {
          const account = accounts.get(id);
          const merged = {...account.permissions};
          for (const {key} of projects) delete merged[key];
          account.permissions = result.current ?? {...merged, ...grants};
          pending.delete(id);
          saved += 1;
        } else if (result?.status === 'conflict' && Object.hasOwn(result, 'current')) {
          conflicts.set(id, result);
        } else {
          errors.set(id, result?.error || '权限保存失败，请重试。');
        }
      }
      feedback.textContent = pending.size
        ? `已保存 ${saved} 位同事的权限，还有 ${pending.size} 位待处理。`
        : `已保存 ${saved} 位同事的权限。`;
    } catch {
      feedback.textContent = '连接暂时不可用，修改仍保留在当前页面。';
    } finally {
      saving = false;
      renderSelected();
      renderQueue();
    }
  }

  discardButton.addEventListener('click', () => {
    if (!pending.size || saving || !window.confirm('取消所有尚未保存的权限修改？')) return;
    for (const [id, conflict] of conflicts) accounts.get(id).permissions = conflict.current;
    pending.clear();
    conflicts.clear();
    errors.clear();
    feedback.textContent = '已取消未保存的修改。';
    renderSelected();
    renderQueue();
  });
  useLatest.addEventListener('click', () => reconcileConflict(false));
  keepChanges.addEventListener('click', () => reconcileConflict(true));
  saveButton.addEventListener('click', saveAll);
  query.addEventListener('input', filterUsers);
  query.form.addEventListener('submit', event => {
    event.preventDefault();
    filterUsers();
    history.replaceState(null, '', userURL(selected));
  });

  footer.hidden = false;
  filterUsers();
  renderSelected();
  renderQueue();
}
