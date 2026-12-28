// EZOS サーバー: パスキー認証 + Web ターミナル。
// ここは入口と振り分けだけ。経路は routes/*.js が表(Route[])で持つ:
//   Route = { method: 'GET'|'POST'|'ANY', path: string | { prefix }, gate: 'open'|'preauth'|'authed',
//             rateLimit?: true, body?: true|bytes, errors?: 'message', handler(ctx) }
//   ctx   = { req, res, url, cfg, body }
import http from 'node:http';
import { loadConfig } from './lib/store.js';
import { createTermServer } from './lib/term.js';
import { hasCommand } from './lib/env.js';
import { sendJson, readBody, L } from './lib/http.js';
import { isAuthed, preAuthRateOk } from './lib/session.js';
import { routes as pageRoutes } from './routes/page.js';
import { routes as authRoutes } from './routes/auth.js';
import { routes as dashboardRoutes } from './routes/dashboard.js';
import { routes as systemRoutes } from './routes/system.js';
import { routes as termRoutes } from './routes/termapi.js';
import { routes as fileRoutes } from './routes/files.js';

const cfg = loadConfig();

const ROUTES = [...pageRoutes, ...authRoutes, ...dashboardRoutes, ...systemRoutes, ...termRoutes, ...fileRoutes];

// gate ごとの検索。method 完全一致 → ANY → 接頭辞の順(接頭辞は静的配信だけ)
function indexRoutes(gate) {
  const exact = new Map();
  const prefix = [];
  for (const r of ROUTES) {
    if (r.gate !== gate) continue;
    if (typeof r.path === 'string') exact.set(`${r.method} ${r.path}`, r);
    else prefix.push(r);
  }
  return (method, p) => exact.get(`${method} ${p}`) || exact.get(`ANY ${p}`) || prefix.find((r) => p.startsWith(r.path.prefix));
}
const findOpen = indexRoutes('open');
const findPreauth = indexRoutes('preauth');
const findAuthed = indexRoutes('authed');

// 回数制限 → 本文の読み取り → ハンドラ。errors:'message' の経路だけ、投げられたエラーの status と message を返す
async function run(route, ctx) {
  const { req, res } = ctx;
  if (route.rateLimit && !preAuthRateOk(req)) {
    sendJson(res, 429, { error: L(req, '試行が多すぎます。しばらく待ってからやり直してください', 'Too many attempts. Please wait and try again.') });
    return;
  }
  if (route.body) ctx.body = await readBody(req, route.body === true ? undefined : route.body);
  if (route.errors !== 'message') { await route.handler(ctx); return; }
  try {
    await route.handler(ctx);
  } catch (e) {
    sendJson(res, e.status || 500, { error: e.message });
  }
}

// 門の順番(動作の一部なので変えないこと): 静的配信・画面 → /api 以外は 404 → POST の独自ヘッダー検査
// → ログイン前の経路 → ログイン検査 → ログイン後の経路
const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, `http://localhost`);
  const p = url.pathname;
  const ctx = { req, res, url, cfg, body: undefined };

  try {
    const open = findOpen(req.method, p);
    if (open) { await open.handler(ctx); return; }

    if (!p.startsWith('/api/')) {
      res.writeHead(404).end('not found');
      return;
    }

    // CSRF対策: POSTは独自ヘッダー必須
    if (req.method === 'POST' && req.headers['x-requested-with'] !== 'ezos') {
      sendJson(res, 400, { error: 'bad request' });
      return;
    }

    const pre = findPreauth(req.method, p);
    if (pre) { await run(pre, ctx); return; }

    if (!isAuthed(req)) {
      sendJson(res, 401, { error: L(req, 'ログインが必要です', 'Login required.') });
      return;
    }

    const route = findAuthed(req.method, p);
    if (!route) {
      sendJson(res, 404, { error: 'unknown endpoint' });
      return;
    }
    await run(route, ctx);
  } catch (e) {
    console.error(e);
    if (!res.headersSent) {
      sendJson(res, 500, { error: 'server error' });
    } else {
      res.end();
    }
  }
});

// WebSocketターミナル
const handleUpgrade = createTermServer({ isAuthed, origin: cfg.origin });

// Caddy(Dockerコンテナ)から host.docker.internal 経由で届くよう docker0 側にもバインドする
const PORT = cfg.port || 3100;
// config.json の hosts 未指定時: Docker が入っている機だけ docker0 にも待受する
// (Docker の無いOS/機で存在しないアドレスへ延々とリトライしないため)
const HOSTS = cfg.hosts || (hasCommand('docker') ? ['127.0.0.1', '172.17.0.1'] : ['127.0.0.1']);
// docker0(172.17.0.1)は Docker デーモン起動後に現れるため、起動順によっては
// bind 時点でアドレス未存在(EADDRNOTAVAIL)になりうる。その場合は現れるまでリトライする。
function bindHost(host, isPrimary) {
  const s = isPrimary ? server : http.createServer(server.listeners('request')[0]);
  s.on('upgrade', handleUpgrade);
  let warned = false;
  s.on('error', (e) => {
    if (e.code === 'EADDRNOTAVAIL') {
      // ログ溢れ防止: 警告は初回のみ。リトライ間隔は3秒→最大60秒まで伸ばす
      if (!warned) console.error(`listen ${host}:${PORT} failed: ${e.message}; retrying until available`);
      warned = true;
      s._ezRetry = Math.min((s._ezRetry || 1500) * 2, 60000);
      setTimeout(() => s.listen(PORT, host), s._ezRetry);
    } else {
      console.error(`listen ${host}:${PORT} failed: ${e.message}`);
    }
  });
  s.listen(PORT, host, () => console.log(`EZOS listening on ${host}:${PORT}`));
}
HOSTS.forEach((host, i) => bindHost(host, i === 0));
