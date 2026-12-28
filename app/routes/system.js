// EZOS 自身の経路: 自己更新(GitHub の最新版を確認 → git pull → 再起動)と Claude 使用量。
import { readJson } from '../lib/store.js';
import { sendJson, audit, L } from '../lib/http.js';
import { checkUpdate, startUpdate, updateStatus } from '../lib/update.js';

async function updateCheck({ res, url }) {
  sendJson(res, 200, await checkUpdate({ force: url.searchParams.get('force') === '1' }));
}

function updateStatusRoute({ res }) {
  sendJson(res, 200, updateStatus());
}

async function updateApply({ req, res, body }) {
  const info = await checkUpdate({ force: true });
  if (!info.repo.git) {
    sendJson(res, 400, { error: L(req, 'git リポジトリではないため自動更新できません', 'Not a git repository; automatic update is unavailable.') });
    return;
  }
  if (info.repo.dirty && !body.force) {
    sendJson(res, 409, { error: L(req, 'ローカルに未コミットの変更があります', 'There are uncommitted local changes.'), changes: info.repo.changes });
    return;
  }
  audit(req, 'update_apply', { force: Boolean(body.force), from: info.repo?.head || null });
  sendJson(res, 200, startUpdate({ force: Boolean(body.force) }));
}

// Claude 使用量 (statusLine フックが data/usage.json へ書き込む)
function usage({ res }) {
  const u = readJson('usage.json', null);
  sendJson(res, 200, { usage: u, now: Math.floor(Date.now() / 1000) });
}

export const routes = [
  { method: 'GET', path: '/api/update/check', gate: 'authed', handler: updateCheck },
  { method: 'GET', path: '/api/update/status', gate: 'authed', handler: updateStatusRoute },
  { method: 'POST', path: '/api/update/apply', gate: 'authed', body: true, handler: updateApply },
  { method: 'GET', path: '/api/usage', gate: 'authed', handler: usage },
];
