"""Single-page HTML UI for DuoManager (vanilla JS, no build step)."""

from __future__ import annotations


def render_index(host: str, port: int) -> str:
    api = f"http://{host}:{port}"
    return _TEMPLATE.replace("__API__", api)


_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<link rel="icon" href="data:,"/>
<title>DuoManager</title>
<style>
  :root { --bg:#0f1117; --panel:#171b24; --card:#1f2430; --line:#2d3342;
          --fg:#e6e8ef; --muted:#9aa0ad; --accent:#7c6cff; --ok:#3fb950;
          --err:#f85149; --warn:#d29922; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:Segoe UI,Arial,sans-serif; background:var(--bg);
         color:var(--fg); }
  header { padding:14px 20px; background:#13161f; border-bottom:1px solid var(--line);
           display:flex; align-items:center; gap:12px; position:sticky; top:0; z-index:2; }
  header h1 { font-size:18px; margin:0; }
  .pill { font-size:12px; padding:2px 8px; border-radius:10px; background:#262b38;
          color:var(--muted); white-space:nowrap; }
  main { padding:18px; display:grid; gap:16px;
         grid-template-columns:repeat(auto-fit,minmax(340px,1fr)); }
  .card { background:var(--card); border:1px solid var(--line); border-radius:8px;
          padding:14px; }
  .full { grid-column:1/-1; }
  .card h2 { font-size:14px; margin:0 0 10px; color:var(--muted);
             text-transform:uppercase; letter-spacing:.5px; }
  .kv { display:grid; grid-template-columns:120px minmax(0,1fr); gap:10px;
        padding:4px 0; border-bottom:1px dashed var(--line); font-size:13px; }
  .kv span:first-child { color:var(--muted); }
  .kv span:last-child { overflow-wrap:anywhere; }
  input, select, button { font-size:13px; padding:7px 9px; border-radius:7px;
                  border:1px solid var(--line); background:#0e1016; color:var(--fg); }
  button { background:var(--accent); border:none; cursor:pointer; font-weight:600; }
  button.secondary { background:#303644; }
  button.warn { background:#7d5a11; }
  button.danger { background:#8a2c2a; }
  button:hover { opacity:.9; }
  .row { display:flex; gap:8px; margin-bottom:8px; flex-wrap:wrap; }
  .row input, .row select { flex:1; min-width:130px; }
  .hint { color:var(--muted); font-size:12px; line-height:1.35; margin:8px 0 0; }
  table { width:100%; border-collapse:collapse; font-size:12px; }
  th, td { text-align:left; padding:6px; border-bottom:1px solid var(--line);
           vertical-align:top; }
  th { color:var(--muted); font-weight:600; }
  code { background:#0a0c11; padding:1px 5px; border-radius:4px; }
  pre { background:#0a0c11; padding:10px; border-radius:7px; max-height:240px;
        overflow:auto; font-size:12px; color:#cdd3df; }
  .status-active,.credit-available { color:var(--ok); }
  .status-error,.credit-exhausted,.credit-error { color:var(--err); }
  .status-switching,.credit-low { color:var(--warn); }
  .status-idle,.credit-unknown { color:var(--muted); }
</style>
</head>
<body>
<header>
  <h1>DuoManager</h1>
  <span class="pill">__API__</span>
  <span class="pill" id="statusPill">status: -</span>
</header>
<main>
  <section class="card">
    <h2>Active Context</h2>
    <div class="kv"><span>Workspace</span><span id="ws">-</span></div>
    <div class="kv"><span>Local API</span><span>__API__</span></div>
    <div class="kv"><span>Account</span><span id="acc">-</span></div>
    <div class="kv"><span>Group</span><span id="grp">-</span></div>
    <div class="kv"><span>Project</span><span id="prj">-</span></div>
    <div class="kv"><span>Status</span><span id="st">-</span></div>
    <div class="kv"><span>Duo backend</span><span id="backend">-</span></div>
    <div class="kv"><span>Filesystem</span><span id="fsActive">-</span></div>
    <div class="row" style="margin-top:10px">
      <button onclick="switchAuto()">Auto switch</button>
      <button class="secondary" onclick="refresh()">Refresh</button>
    </div>
  </section>

  <section class="card">
    <h2>Claude API</h2>
    <div class="kv"><span>Base URL</span><span><code>__API__/v1</code></span></div>
    <div class="kv"><span>Model</span><span><code>claude_opus_4_8</code></span></div>
    <div class="kv"><span>Auth</span><span>any bearer token or empty</span></div>
    <p class="hint">
      POST /v1/chat/completions runs Duo with the active context. If no context
      is active, DuoManager applies the first available one first.
    </p>
  </section>

  <section class="card">
    <h2>Workspace</h2>
    <div class="row">
      <input id="wsPath" placeholder="C:\\path\\to\\project"/>
      <button onclick="setWorkspace()">Set</button>
    </div>
    <p class="hint">Context apply runs from this folder with -ProjectPath ".".</p>
  </section>

  <section class="card">
    <h2>Filesystem</h2>
    <div class="row">
      <select id="fsScope">
        <option value="workspace">Workspace only</option>
        <option value="desktop">Workspace + Desktop read</option>
        <option value="all">Full filesystem</option>
      </select>
      <button id="fsSave" onclick="setFilesystemScope()">Save</button>
    </div>
    <p class="hint">
      Direct Duo uses this scope for local actions. Full filesystem allows
      reading and writing by absolute path.
    </p>
  </section>

  <section class="card">
    <h2>Add User Token</h2>
    <div class="row">
      <input id="tok" placeholder="GitLab user access token"/>
      <button onclick="addAccount()">Add + discover</button>
    </div>
    <p class="hint">
      Tokens are stored locally and shown only masked. Discovery reads owned
      GitLab groups, group members, and group projects visible to the token.
    </p>
  </section>

  <section class="card">
    <h2>Discovery</h2>
    <div class="kv"><span>Auto rescan</span><span id="discoverAuto">-</span></div>
    <div class="kv"><span>State</span><span id="discoverState">-</span></div>
    <div class="kv"><span>Last run</span><span id="discoverLast">-</span></div>
    <div class="kv"><span>Last result</span><span id="discoverSummary">-</span></div>
    <div class="row">
      <button onclick="discoverAll()">Rescan all now</button>
      <button class="secondary" onclick="syncGroups()">Sync members only</button>
    </div>
    <p class="hint">
      Groups and projects are imported from GitLab tokens automatically. Manual
      group entry is kept only as a hidden API fallback.
    </p>
  </section>

  <section class="card full">
    <h2>Users</h2>
    <table><thead><tr><th>User</th><th>UID</th><th>Token</th><th>Token status</th>
      <th>Credits</th><th>Available</th><th>Source</th><th></th></tr></thead>
      <tbody id="accTable"></tbody></table>
  </section>

  <section class="card full">
    <h2>Groups</h2>
    <table><thead><tr><th>Group</th><th>Owner</th><th>Members</th><th>Status</th>
      <th>Last sync</th><th>Error</th><th></th></tr></thead>
      <tbody id="grpTable"></tbody></table>
  </section>

  <section class="card full">
    <h2>Group Members</h2>
    <table><thead><tr><th>Group</th><th>Username</th><th>Name</th><th>GitLab UID</th>
      <th>Access</th><th>Linked user</th></tr></thead>
      <tbody id="memberTable"></tbody></table>
  </section>

  <section class="card">
    <h2>Projects</h2>
    <table><thead><tr><th>Slug</th><th>Status</th></tr></thead>
      <tbody id="prjTable"></tbody></table>
  </section>

  <section class="card full">
    <h2>Contexts</h2>
    <table><thead><tr><th>User</th><th>Group</th><th>Project</th>
      <th>Available</th><th></th></tr></thead>
      <tbody id="ctxTable"></tbody></table>
  </section>

  <section class="card full">
    <h2>Logs</h2>
    <pre id="logs"></pre>
  </section>
</main>
<script>
const API = "__API__";
let accounts = [];
async function get(p){ return (await fetch(API+p)).json(); }
async function post(p,b){ return (await fetch(API+p,{method:'POST',
  headers:{'Content-Type':'application/json'}, body:JSON.stringify(b||{})})).json(); }
function esc(s){ return String(s ?? '').replace(/[&<>"']/g,
  ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch])); }
function fmtTime(ts){ return ts ? new Date(ts*1000).toLocaleString() : '-'; }
function creditText(x){
  const status = x.credit_status || 'unknown';
  const n = x.credits_remaining;
  return `<span class="credit-${esc(status)}">${esc(status)}</span>`+
    (n === null || n === undefined ? '' : ` / ${esc(n)}`);
}

async function refresh(){
  const s = await get('/api/status');
  ws.textContent = s.workspace || '(not set)';
  acc.textContent = s.active_account || '-';
  grp.textContent = s.active_group || '-';
  prj.textContent = s.active_project || '-';
  st.textContent = s.status;
  st.className = 'status-'+s.status;
  backend.textContent = s.duo_backend || '-';
  fsActive.textContent = s.filesystem_scope || 'workspace';
  fsScope.value = s.filesystem_scope || 'workspace';
  statusPill.textContent = 'status: '+s.status;
  const d = s.discovery || {};
  const last = d.last_summary || {};
  discoverAuto.textContent = d.enabled
    ? `every ${Math.max(1, Math.round((d.interval_seconds || 900)/60))} min`
    : 'off';
  discoverState.textContent = d.running ? 'running' : 'idle';
  discoverLast.textContent = fmtTime(d.last_run_at);
  discoverSummary.textContent = Object.keys(last).length
    ? `${last.groups || 0} groups, ${last.projects || 0} projects, `+
      `${last.members || 0} members, ${last.errors || 0} errors`
    : '-';

  accounts = (await get('/api/accounts')).accounts;
  accTable.innerHTML = accounts.map(x=>`<tr><td>${esc(x.username)}</td>
    <td>${esc(x.gitlab_user_id||'')}</td><td><code>${esc(x.token_masked)}</code></td>
    <td>${esc(x.token_status)}</td><td>${creditText(x)}</td>
    <td>${esc(x.available)}</td><td>${esc(x.source)}</td>
    <td><button onclick="discoverAccount(${x.id})">discover</button>
        <button class="secondary" onclick="markCredits(${x.id},'available')">ok</button>
        <button class="danger" onclick="markCredits(${x.id},'exhausted')">exhausted</button></td>
    </tr>`).join('');

  const groups = (await get('/api/groups')).groups;
  grpTable.innerHTML = groups.map(x=>`<tr><td>${esc(x.group_path)}</td>
    <td>${esc(x.owner_username || x.owner_account_id)}</td>
    <td>${esc(x.member_count || 0)}</td><td>${esc(x.status)}</td>
    <td>${esc(fmtTime(x.last_synced_at))}</td><td>${esc(x.last_error || '')}</td>
    <td><button onclick="syncGroup(${x.id})">Sync</button></td></tr>`).join('');

  const members = (await get('/api/members')).members;
  memberTable.innerHTML = members.map(x=>`<tr><td>${esc(x.group_path)}</td>
    <td>${esc(x.username)}</td><td>${esc(x.name)}</td>
    <td>${esc(x.gitlab_user_id)}</td><td>${esc(x.access_level)}</td>
    <td>${esc(x.linked_username || '')}</td></tr>`).join('');

  const projects = (await get('/api/projects')).projects;
  prjTable.innerHTML = projects.map(x=>`<tr><td>${esc(x.project_slug)}</td>
    <td>${esc(x.status)}</td></tr>`).join('');

  const contexts = (await get('/api/contexts')).contexts;
  ctxTable.innerHTML = contexts.map(x=>`<tr><td>${esc(x.username)}</td>
    <td>${esc(x.group_path)}</td><td>${esc(x.project_slug)}</td>
    <td>${esc(x.available)}</td><td><button onclick="applyCtx(${x.id})">Apply</button></td>
    </tr>`).join('');

  const l = (await get('/api/logs')).logs;
  logs.textContent = l.map(x=>`[${new Date(x.ts*1000).toISOString()}] `+
    `${x.level.toUpperCase()} ${x.category}: ${x.message}`).join('\n');
}

async function setWorkspace(){ alertResp(await post('/api/workspace',{path:wsPath.value})); }
async function setFilesystemScope(){ alertResp(await post('/api/filesystem',{scope:fsScope.value})); }
async function addAccount(){ alertResp(await post('/api/accounts',{token:tok.value,discover:true})); tok.value=''; }
async function discoverAccount(id){ alertResp(await post('/api/accounts/discover',{account_id:id})); }
async function discoverAll(){ alertResp(await post('/api/accounts/discover',{})); }
async function syncGroup(id){ alertResp(await post('/api/groups/sync',{group_id:id})); }
async function syncGroups(){ alertResp(await post('/api/groups/sync',{})); }
async function applyCtx(id){ alertResp(await post('/api/apply',{context_id:id})); }
async function switchAuto(){ alertResp(await post('/api/switch',{})); }
async function markCredits(id,status){ alertResp(await post('/api/accounts/credits',
  {account_id:id,status:status})); }
function alertResp(r){ if(r && r.error){ alert('Error: '+r.error); } refresh(); }
refresh(); setInterval(refresh, 5000);
</script>
</body>
</html>
"""
