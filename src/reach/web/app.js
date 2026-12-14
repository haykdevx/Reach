// Reach owner page: approve requests, set what each PC allows, read the record, undo.
// Everything from the hub is put on the page with textContent, never as HTML.

const TOKEN_KEY = 'reach-owner';
const $ = (id) => document.getElementById(id);
let token = '';
let machines = [];
let older = [];            // record rows loaded with "Show older"
let filter = '';
const rows = new Map();    // action id -> { sig, el }
const asks = new Map();

const VERB = {
  run_command: 'Ran', read_file: 'Read', list_dir: 'Listed', write_file: 'Wrote', make_dir: 'Made folder',
  move_path: 'Moved', delete_path: 'Deleted', system_info: 'Looked at system info', undo: 'Undid',
};
const ASK = {
  run_command: 'run a command', write_file: 'write a file', make_dir: 'make a folder', move_path: 'move something',
  delete_path: 'delete something', undo: 'undo an earlier action', read_file: 'read a file', list_dir: 'list a folder',
  system_info: 'look at system info',
};
const RULES = [['read', 'Look at files'], ['write', 'Change files'], ['run', 'Run commands']];
const CHOICES = [['allow', 'Allow'], ['ask', 'Ask me'], ['deny', 'Block']];

function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'text') el.textContent = v;
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid instanceof Node ? kid : String(kid));
  return el;
}

async function api(method, path, body) {
  const r = await fetch(path, {
    method,
    headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (r.status === 401) { signOut('That token does not open this hub.'); throw new Error('signed out'); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || `The hub answered ${r.status}`);
  return data;
}

function toast(text) {
  const t = $('toast');
  t.textContent = text;
  t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { t.hidden = true; }, 3500);
}

const ago = (ts) => {
  const d = new Date(ts * 1000);
  const same = d.toDateString() === new Date().toDateString();
  return same ? d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
    : d.toLocaleDateString([], { month: 'short', day: 'numeric' });
};

function target(a) {
  const x = a.args || {};
  switch (a.tool) {
    case 'run_command': return x.command || '';
    case 'move_path': return `${x.source} → ${x.destination}`;
    case 'undo': return `#${x.action}`;
    case 'system_info': return '';
    default: return (x.path || '') + (x.append ? ' (added to the end)' : '');
  }
}

function output(a) {
  if (a.status === 'failed' || a.status === 'denied' || a.status === 'expired') return a.error || a.status;
  const r = a.result;
  if (r == null) return '';
  if (a.tool === 'run_command') {
    return [`exit code ${r.exit_code} in ${r.seconds}s${r.timed_out ? ' (stopped: took too long)' : ''}`,
      r.stdout, r.stderr].filter(Boolean).join('\n');
  }
  if (a.tool === 'read_file') return (r.content || '').slice(0, 4000);
  if (a.tool === 'list_dir') return r.entries.map((e) => e.name + (e.type === 'dir' ? '/' : '')).join('\n');
  return JSON.stringify(r, null, 1);
}

// ---- waiting for the owner ----------------------------------------------
function askCard(a) {
  // Decide on the full request, not the shortened copy kept on the record.
  const x = a.full_args || a.args || {};
  const pc = machines.find((m) => m.id === a.machine_id);
  let detail = target({ ...a, args: x });
  if (a.tool === 'run_command' && (x.cwd || x.shell)) {
    detail += `\n\n${x.cwd ? `in ${x.cwd}` : 'in the home folder'}${x.shell ? `, using ${x.shell}` : ''}`;
  }
  if (a.tool === 'write_file' && x.content) detail += `\n\n${x.content}`;
  let note = 'Can be undone';
  if (a.tool === 'run_command') {
    if (!x.cwd) note = 'Cannot be undone: no folder given';
    else if (x.snapshot === false) note = 'Cannot be undone: the app turned snapshots off';
    else note = `Files in ${x.cwd} can be restored`;
  }
  const long = a.tool === 'run_command' && (x.command || '').length > 300
    ? h('p', { class: 'ask-warn', text: `This command is ${x.command.length} characters long. Scroll through all of it before you approve.` })
    : null;
  const decide = async (verb, btn) => {
    btn.disabled = true;
    try { await api('POST', `/api/actions/${a.id}/${verb}`, {}); toast(verb === 'approve' ? 'Approved' : 'Refused'); refresh(); }
    catch (e) { toast(e.message); btn.disabled = false; }
  };
  const yes = h('button', { type: 'button', class: 'btn primary', text: 'Approve' });
  const no = h('button', { type: 'button', class: 'btn danger', text: 'Say no' });
  yes.addEventListener('click', () => decide('approve', yes));
  no.addEventListener('click', () => decide('deny', no));
  return h('article', { class: 'ask', 'aria-label': `Request #${a.id}` },
    h('div', { class: 'ask-who' }, h('b', { text: a.actor }), ` wants to ${ASK[a.tool] || a.tool} on `,
      h('b', { text: a.machine_name }), pc && !pc.online ? ' (offline right now)' : ''),
    h('pre', { class: 'ask-detail', text: detail || '(no details)' }),
    long,
    a.reason ? h('p', { class: 'ask-why', text: a.reason }) : null,
    h('div', { class: 'ask-buttons' }, yes, no, h('span', { class: 'note', text: `#${a.id}. ${note}` })));
}

function renderWaiting(pending) {
  const list = $('waiting-list');
  const seen = new Set();
  pending.slice().reverse().forEach((a) => {
    seen.add(a.id);
    if (!asks.has(a.id)) { const el = askCard(a); asks.set(a.id, el); list.append(el); }
  });
  for (const [id, el] of asks) if (!seen.has(id)) { el.remove(); asks.delete(id); }
  $('waiting-empty').hidden = pending.length > 0;
  $('waiting-title').textContent = pending.length ? `Waiting for you (${pending.length})` : 'Waiting for you';
  document.title = pending.length ? `(${pending.length}) Reach` : 'Reach';
}

// ---- PCs ----------------------------------------------------------------
function pcCard(m) {
  const limits = [];
  if (m.caps && m.caps.length < 3) limits.push(`this PC itself only allows: ${m.caps.join(', ')}`);
  if (m.roots && m.roots.length) limits.push(`only inside ${m.roots.join(', ')}`);
  const rules = RULES.map(([cls, label]) => h('div', { class: 'rule' }, h('span', { text: label }),
    h('div', { class: 'seg', role: 'group', 'aria-label': `${label} on ${m.name}` },
      CHOICES.map(([v, word]) => h('button', {
        type: 'button', 'data-v': v, 'aria-pressed': String(m.policy[cls] === v), text: word,
        onclick: async () => {
          try { await api('PUT', `/api/machines/${m.id}/policy`, { [cls]: v }); refresh(); }
          catch (e) { toast(e.message); }
        },
      })))));
  const remove = h('button', { type: 'button', class: 'btn quiet small', text: 'Remove PC' });
  remove.addEventListener('click', async () => {
    if (!confirm(`Remove ${m.name}? It will need a new setup code to come back.`)) return;
    try { await api('DELETE', `/api/machines/${m.id}`); toast(`${m.name} removed`); refresh(); }
    catch (e) { toast(e.message); }
  });
  return h('article', { class: 'pc' },
    h('div', { class: 'pc-head' }, h('span', { class: `dot ${m.online ? 'on' : ''}`, title: m.online ? 'Online' : 'Offline' }),
      h('span', { class: 'pc-name', text: m.name }), h('span', { class: 'pc-os', text: m.os || '' })),
    limits.length ? h('p', { class: 'pc-limit', text: limits.join('; ') }) : null,
    h('div', { class: 'rules' }, rules),
    h('div', { class: 'pc-foot' }, remove));
}

function renderPcs() {
  const sig = JSON.stringify(machines);
  if (renderPcs.sig === sig) return;
  renderPcs.sig = sig;
  const list = $('pc-list');
  list.replaceChildren(...(machines.length ? machines.map(pcCard)
    : [h('p', { class: 'calm', text: 'No PCs yet. Use "Add a PC" to connect one.' })]));
  const sel = $('record-filter');
  sel.replaceChildren(h('option', { value: '', text: 'All' }),
    ...machines.map((m) => h('option', { value: m.id, text: m.name, selected: m.id === filter })));
}

// ---- the record ---------------------------------------------------------
function verbFor(a) {
  if (a.status === 'done' || a.status === 'failed') return `${VERB[a.tool] || a.tool} `;
  return `Asked to ${ASK[a.tool] || a.tool}: `;
}

function entry(a) {
  const undone = !!a.undone_by;
  const status = undone ? 'undone' : a.status;
  const label = { done: 'Done', failed: 'Failed', denied: 'Refused', expired: 'Expired', pending: 'Waiting',
    approved: 'Approved', running: 'Running', undone: `Undone by #${a.undone_by}` }[status] || status;
  const side = h('span', { class: 'side' }, h('span', { class: `status ${status}`, text: label }));
  if (a.undoable && !undone && a.status === 'done') {
    const b = h('button', { type: 'button', class: 'btn small', text: 'Undo', title: a.undo_note || 'Put it back' });
    b.addEventListener('click', async (ev) => {
      ev.preventDefault(); ev.stopPropagation();
      b.disabled = true;
      try {
        const u = await api('POST', `/api/actions/${a.id}/undo?wait=30`, {});
        toast(u.status === 'done' ? `#${a.id} undone` : `Undo: ${u.error || u.status}`);
        refresh();
      } catch (e) { toast(e.message); b.disabled = false; }
    });
    side.append(b);
  }
  const why = a.reason ? `. Why: ${a.reason}` : '';
  const text = output(a);
  return h('li', {}, h('details', { class: `entry ${undone ? 'is-undone' : ''}` },
    h('summary', {},
      h('span', { class: 'when', text: ago(a.ts) }),
      h('span', { class: 'what' },
        h('div', { class: 'line' }, h('span', { class: 'verb', text: verbFor(a) }),
          h('span', { class: 'target', text: target(a) })),
        h('div', { class: 'meta', text: `#${a.id} on ${a.machine_name}, by ${a.actor}${why}` })),
      side),
    text ? h('pre', { class: 'output', text }) : null));
}

function renderRecord(latest) {
  const list = $('record-list');
  const all = latest.concat(older.filter((o) => !latest.some((l) => l.id === o.id)));
  const keep = new Set();
  let prev = null;
  for (const a of all) {
    keep.add(a.id);
    const sig = `${a.status}|${a.undone_by}|${a.undoable}`;
    let row = rows.get(a.id);
    if (!row || row.sig !== sig) {
      const el = entry(a);
      if (row) { el.firstChild.open = row.el.firstChild.open; row.el.replaceWith(el); }
      row = { sig, el };
      rows.set(a.id, row);
    }
    if (prev ? prev.nextSibling !== row.el : list.firstChild !== row.el) {
      if (prev) prev.after(row.el); else list.prepend(row.el);
    }
    prev = row.el;
  }
  for (const [id, row] of rows) if (!keep.has(id)) { row.el.remove(); rows.delete(id); }
  if (!all.length && !list.querySelector('.calm')) list.append(h('li', { class: 'calm', text: 'Nothing has happened yet.' }));
  if (all.length) list.querySelector('.calm')?.remove();
  $('record-more').hidden = all.length < 50;
}

// ---- loop ---------------------------------------------------------------
async function refresh() {
  try {
    const q = filter ? `&machine=${encodeURIComponent(filter)}` : '';
    const [ms, pend, rec] = await Promise.all([
      api('GET', '/api/machines'), api('GET', '/api/record?status=pending&limit=100'), api('GET', `/api/record?limit=50${q}`)]);
    machines = ms.machines;
    renderPcs();
    renderWaiting(pend.actions);
    renderRecord(rec.actions);
  } catch (e) {
    if (e.message !== 'signed out') toast(`Cannot reach the hub: ${e.message}`);
  }
}

async function loadOlder() {
  const shown = [...rows.keys()];
  if (!shown.length) return;
  const q = filter ? `&machine=${encodeURIComponent(filter)}` : '';
  const more = await api('GET', `/api/record?limit=50&before=${Math.min(...shown)}${q}`);
  older = older.concat(more.actions);
  if (more.actions.length < 50) $('record-more').hidden = true;
  refresh();
}

// ---- dialogs ------------------------------------------------------------
function copyBlock(text) {
  const btn = h('button', { type: 'button', class: 'btn small', text: 'Copy' });
  btn.addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(text); btn.textContent = 'Copied'; } catch { toast('Select the text and copy it'); }
  });
  return h('div', { class: 'copy' }, h('pre', { text }), btn);
}

function openDialog(title, ...content) {
  $('dlg-title').textContent = title;
  $('dlg-content').replaceChildren(...content);
  $('dlg').showModal();
}

async function addPc(url) {
  try {
    const c = await api('POST', '/api/codes', url ? { url } : {});
    const parts = [h('p', { text: 'On the other PC, install Reach and run this. The code works once, for an hour.' }),
      copyBlock(`reach join ${c.code}`)];
    if (c.local_only) {
      const input = h('input', { type: 'url', placeholder: 'http://192.168.1.20:7420', 'aria-label': 'Hub address' });
      const again = h('button', { type: 'button', class: 'btn', text: 'Make code for this address' });
      again.addEventListener('click', () => addPc(input.value.trim()));
      parts.push(h('p', { class: 'warn', text: `This code points at ${c.hub}, which only works on this PC. `
        + 'Start the hub with --host 0.0.0.0 and give the address other PCs can use:' }), h('div', { class: 'copy' }, input, again));
    }
    openDialog('Add a PC', ...parts);
  } catch (e) { toast(e.message); }
}

function addApp() {
  const input = h('input', { value: 'claude-code', 'aria-label': 'App name' });
  const go = h('button', { type: 'button', class: 'btn primary', text: 'Create access' });
  go.addEventListener('click', async () => {
    try {
      const app = await api('POST', '/api/apps', { name: input.value.trim() });
      const hub = location.origin;
      const cfg = JSON.stringify({ mcpServers: { reach: { command: 'reach', args: ['mcp'],
        env: { REACH_HUB: hub, REACH_TOKEN: app.token } } } }, null, 2);
      openDialog(`${app.name} can now use Reach`,
        h('p', { text: 'The token is shown once. Claude Code:' }),
        copyBlock(`claude mcp add reach --scope user -e REACH_HUB=${hub} -e REACH_TOKEN=${app.token} -- reach mcp`),
        h('p', { text: 'Claude Desktop, Cursor and other MCP apps:' }), copyBlock(cfg),
        h('p', { class: 'calm', text: 'It can ask; you decide. Its requests appear at the top of this page.' }));
    } catch (e) { toast(e.message); }
  });
  openDialog('Connect an AI app', h('p', { text: 'Give the app a name so you can tell its actions apart on the record.' }),
    h('div', { class: 'copy' }, input, go));
}

// ---- sign in ------------------------------------------------------------
function signOut(message) {
  localStorage.removeItem(TOKEN_KEY);
  token = '';
  clearInterval(refresh.timer);
  $('app').hidden = true;
  $('top-actions').hidden = true;
  $('signin').hidden = false;
  $('signin-error').textContent = message || '';
}

async function start() {
  try {
    const me = await api('GET', '/api/me');
    if (me.role !== 'owner') { signOut('That is an AI app token. Sign in with the owner token.'); return; }
  } catch (e) {
    if (e.message !== 'signed out') { $('signin').hidden = false; $('signin-error').textContent = e.message; }
    return;
  }
  $('signin').hidden = true;
  $('app').hidden = false;
  $('top-actions').hidden = false;
  await refresh();
  refresh.timer = setInterval(() => { if (!document.hidden) refresh(); }, 2000);
}

function boot() {
  const m = location.hash.match(/owner=([^&]+)/);
  if (m) {
    localStorage.setItem(TOKEN_KEY, decodeURIComponent(m[1]));
    history.replaceState(null, '', location.pathname);
  }
  token = localStorage.getItem(TOKEN_KEY) || '';
  $('signin-form').addEventListener('submit', (ev) => {
    ev.preventDefault();
    const raw = $('signin-token').value.trim();
    const found = raw.match(/owner=([^&\s]+)/);
    token = found ? decodeURIComponent(found[1]) : raw;
    localStorage.setItem(TOKEN_KEY, token);
    start();
  });
  $('btn-add-pc').addEventListener('click', () => addPc());
  $('btn-add-app').addEventListener('click', addApp);
  $('record-more').addEventListener('click', loadOlder);
  $('record-filter').addEventListener('change', (ev) => {
    filter = ev.target.value; older = [];
    for (const row of rows.values()) row.el.remove();
    rows.clear();
    refresh();
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden && token) refresh(); });
  if (token) start(); else signOut();
}

boot();
