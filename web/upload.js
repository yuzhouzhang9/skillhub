// /upload page: publish a zip with a publisher token (Bearer). The token lives only in sessionStorage.
const TOKEN_KEY = 'skillhub.publisherToken';
const MAX_ARCHIVE_BYTES = 8 * 1024 * 1024;
const MAX_TAGS = 12;
const MAX_TAG_CHARS = 24;
const SEMVER = /^(?:0|[1-9]\d{0,5})\.(?:0|[1-9]\d{0,5})\.(?:0|[1-9]\d{0,5})$/;

const $ = id => document.getElementById(id);
const form = $('upload-form');
const token = $('token');
const tokenToggle = $('token-toggle');
const tokenCheck = $('token-check');
const tokenClear = $('token-clear');
const tokenStatus = $('token-status');
const file = $('file');
const drop = $('drop');
const fileName = $('file-name');
const fileMeta = $('file-meta');
const version = $('version');
const tags = $('tags');
const submit = $('submit');
const result = $('result');

const storage = {
  get() {
    try { return sessionStorage.getItem(TOKEN_KEY) || ''; } catch { return ''; }
  },
  set(value) {
    try {
      if (value) sessionStorage.setItem(TOKEN_KEY, value);
      else sessionStorage.removeItem(TOKEN_KEY);
    } catch { /* storage unavailable: the token simply is not remembered */ }
  },
};

const el = (tag, className, text) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
};

function formatBytes(bytes) {
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
  return (bytes / 1024 / 1024).toFixed(2) + ' MB';
}

// Bearer requests omit browser credentials: no cached Basic header, and a 401 never opens a login dialog.
function api(path, options = {}) {
  return fetch(path, {
    ...options,
    credentials: 'omit',
    cache: 'no-store',
    headers: { Accept: 'application/json', Authorization: 'Bearer ' + token.value.trim(), ...options.headers },
  });
}

async function readError(response) {
  let code = 'http_' + response.status;
  let message = '';
  try {
    const body = await response.json();
    if (body && body.error) {
      code = body.error.code || code;
      message = body.error.message || '';
    }
  } catch { /* non-JSON error body */ }
  if (response.status === 401) message = '发布令牌无效或已被吊销，请检查后重试（令牌以 shp_ 开头，可联系管理员获取）。';
  if (!message) message = `请求失败（HTTP ${response.status}）`;
  return { code, message, status: response.status };
}

/* ---------- Token ---------- */
function setTokenStatus(state, text) {
  tokenStatus.dataset.state = state;
  tokenStatus.textContent = text;
}

function syncTokenClear() {
  tokenClear.hidden = !storage.get();
}

let checkSeq = 0;
async function verifyToken({ quiet = false } = {}) {
  const value = token.value.trim();
  token.removeAttribute('aria-invalid');
  if (!value) {
    if (!quiet) {
      setTokenStatus('error', '请先填写发布令牌');
      token.setAttribute('aria-invalid', 'true');
      token.focus();
    }
    return null;
  }
  const seq = ++checkSeq;
  setTokenStatus('busy', '正在验证…');
  tokenCheck.disabled = true;
  try {
    const response = await api('/api/v1/whoami');
    if (seq !== checkSeq) return null;
    if (!response.ok) {
      const error = await readError(response);
      setTokenStatus('error', response.status === 401 ? '令牌无效或已被吊销' : error.message);
      token.setAttribute('aria-invalid', 'true');
      return null;
    }
    const body = await response.json();
    if (!body.publisher) {
      setTokenStatus('error', '这不是发布令牌');
      token.setAttribute('aria-invalid', 'true');
      return null;
    }
    setTokenStatus('ok', `已验证 · 发布者 ${body.publisher}`);
    return body.publisher;
  } catch {
    if (seq === checkSeq) setTokenStatus('error', '网络错误，无法验证令牌');
    return null;
  } finally {
    if (seq === checkSeq) tokenCheck.disabled = false;
  }
}

token.addEventListener('input', () => {
  checkSeq++;
  tokenCheck.disabled = false;
  token.removeAttribute('aria-invalid');
  setTokenStatus('', '尚未验证');
  storage.set(token.value.trim());
  syncTokenClear();
});
token.addEventListener('change', () => {
  if (token.value.trim()) verifyToken({ quiet: true });
});
tokenCheck.addEventListener('click', () => verifyToken());
tokenToggle.addEventListener('click', () => {
  const show = token.type === 'password';
  token.type = show ? 'text' : 'password';
  tokenToggle.textContent = show ? '隐藏' : '显示';
  tokenToggle.setAttribute('aria-pressed', String(show));
});
tokenClear.addEventListener('click', () => {
  storage.set('');
  token.value = '';
  checkSeq++;
  tokenCheck.disabled = false;
  setTokenStatus('', '已清除，尚未填写令牌');
  syncTokenClear();
  token.focus();
});

/* ---------- File ---------- */
function fileProblem(picked) {
  if (!picked) return '请选择要上传的 zip 文件';
  if (!/\.zip$/i.test(picked.name)) return '只支持 .zip 文件';
  if (picked.size === 0) return '文件是空的';
  if (picked.size > MAX_ARCHIVE_BYTES) return `文件 ${formatBytes(picked.size)}，超过 8 MiB 上限`;
  return '';
}

function showFile() {
  const picked = file.files[0];
  drop.removeAttribute('aria-invalid');
  drop.classList.toggle('has-file', Boolean(picked));
  if (!picked) {
    fileName.textContent = '选择或拖入 zip 文件';
    fileMeta.textContent = '不超过 8 MiB';
    return;
  }
  fileName.textContent = picked.name;
  const problem = fileProblem(picked);
  fileMeta.textContent = problem || `${formatBytes(picked.size)} · 点击可重新选择`;
  if (problem) drop.setAttribute('aria-invalid', 'true');
}
file.addEventListener('change', showFile);
for (const type of ['dragenter', 'dragover']) drop.addEventListener(type, () => drop.classList.add('is-over'));
for (const type of ['dragleave', 'drop']) drop.addEventListener(type, () => drop.classList.remove('is-over'));

/* ---------- Result ---------- */
const ICONS = {
  ok: '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/></svg>',
  error: '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M12 8v4"/><path d="M12 16h.01"/></svg>',
};

function heading(icon, text) {
  const h2 = el('h2');
  h2.innerHTML = ICONS[icon];
  h2.append(el('span', '', text));
  return h2;
}

function link(href, text, quiet) {
  const a = el('a', 'sh-button is-small' + (quiet ? ' is-quiet' : ''), text);
  a.href = href;
  return a;
}

const KIND_LABELS = {
  community: '社区技能',
  'curated-update': '精选技能更新',
  'reference-package': '技能介绍补充安装包',
};

function showSuccess(body) {
  const { skill, release } = body;
  result.className = 'sh-result is-success';
  const meta = el('dl', 'sh-result-meta');
  const row = (label, value, mono) => {
    const dd = el('dd');
    if (mono) dd.append(el('code', '', value));
    else dd.textContent = value;
    meta.append(el('dt', '', label), dd);
  };
  row('技能', `${skill.title}（${skill.name}）`);
  row('版本', release.version, true);
  row('类型', KIND_LABELS[release.kind] || release.kind);
  row('大小', formatBytes(release.size));
  row('sha256', release.sha256, true);
  row('发布者', release.uploader);

  const links = el('div', 'sh-result-links');
  links.append(link(skill.urls.page, '查看技能页'));
  if (skill.urls.files) links.append(link(skill.urls.files, '浏览文件', true));
  links.append(link(skill.urls.api, '接口数据', true));
  const again = el('button', 'sh-button is-small is-quiet', '继续上传');
  again.type = 'button';
  again.addEventListener('click', () => {
    result.hidden = true;
    file.focus();
  });
  links.append(again);

  result.replaceChildren(
    heading('ok', `已发布 ${skill.name} ${release.version}`),
    el('p', '', '技能目录、技能页、文件浏览和安装命令已切换到这个版本。'),
    meta,
    links,
  );
  revealResult();
}

function showError(error) {
  result.className = 'sh-result is-error';
  const detail = el('p');
  detail.append('错误码 ', el('code', '', error.code));
  if (error.status) detail.append(` · HTTP ${error.status}`);
  result.replaceChildren(heading('error', '上传失败'), el('p', '', error.message), detail);
  revealResult();
}

function revealResult() {
  result.hidden = false;
  result.focus({ preventScroll: true });
  result.scrollIntoView({ behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth', block: 'nearest' });
}

/* ---------- Submit ---------- */
function parseTags(text) {
  return text.split(/[,，]/).map(tag => tag.trim()).filter(Boolean);
}

function validate() {
  for (const node of [version, tags]) node.removeAttribute('aria-invalid');
  if (!token.value.trim()) {
    token.setAttribute('aria-invalid', 'true');
    return { field: token, message: '请先填写发布令牌（联系管理员获取）' };
  }
  const problem = fileProblem(file.files[0]);
  if (problem) {
    drop.setAttribute('aria-invalid', 'true');
    return { field: file, message: problem };
  }
  const wanted = version.value.trim();
  if (wanted && !SEMVER.test(wanted)) {
    version.setAttribute('aria-invalid', 'true');
    return { field: version, message: '版本号必须是 x.y.z 格式，每段为 0–999999（如 1.2.3）' };
  }
  const list = parseTags(tags.value);
  if (list.length > MAX_TAGS || list.some(tag => [...tag].length > MAX_TAG_CHARS)) {
    tags.setAttribute('aria-invalid', 'true');
    return { field: tags, message: `标签最多 ${MAX_TAGS} 个，每个不超过 ${MAX_TAG_CHARS} 个字` };
  }
  return null;
}

let busy = false;
form.addEventListener('submit', async event => {
  event.preventDefault();
  if (busy) return;
  const invalid = validate();
  if (invalid) {
    showError({ code: 'invalid_input', message: invalid.message });
    invalid.field.focus({ preventScroll: true });
    return;
  }

  const data = new FormData();
  data.append('file', file.files[0], file.files[0].name);
  for (const id of ['version', 'title', 'summary']) {
    const value = $(id).value.trim();
    if (value) data.append(id, value);
  }
  const list = parseTags(tags.value);
  if (list.length) data.append('tags', list.join(','));

  busy = true;
  submit.disabled = true;
  submit.setAttribute('aria-busy', 'true');
  submit.lastElementChild.textContent = '正在上传…';
  try {
    const response = await api('/api/v1/skills', { method: 'POST', body: data });
    if (response.status === 201) {
      showSuccess(await response.json());
      if (!tokenStatus.dataset.state || tokenStatus.dataset.state !== 'ok') verifyToken({ quiet: true });
      file.value = '';
      showFile();
      version.value = '';
    } else {
      const error = await readError(response);
      if (response.status === 401) {
        setTokenStatus('error', '令牌无效或已被吊销');
        token.setAttribute('aria-invalid', 'true');
      }
      showError(error);
    }
  } catch {
    showError({ code: 'network_error', message: '网络错误，上传没有完成。请检查连接后重试。' });
  } finally {
    busy = false;
    submit.disabled = false;
    submit.removeAttribute('aria-busy');
    submit.lastElementChild.textContent = '发布技能';
  }
});

/* ---------- Init ---------- */
const saved = storage.get();
if (saved) {
  token.value = saved;
  verifyToken({ quiet: true });
}
syncTokenClear();
showFile();
