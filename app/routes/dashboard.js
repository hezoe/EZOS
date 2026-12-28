// ダッシュボード(2026-12-04): 運用しているサービスの健全性を絵で見せる(ログイン中のみ)。
// 値は root で動く ezos-dashboard-collector(ops/dashboard)が DASHBOARD_STATUS に書いた JSON を読むだけ(AI は使わない)。
// 唯一の書き込み経路は「すべて対処」(fixall)で、固定の文例だけで作った命令文を新しい端末の Claude に送る。
import fs from 'node:fs';
import path from 'node:path';
import { HOME } from '../lib/env.js';
import { sendJson, audit, esc, isRTL, langMode } from '../lib/http.js';
import { isAuthed } from '../lib/session.js';
import { waitIdle, sendText, createSession } from '../lib/termstate.js';
import { addTerminal } from '../lib/terminals.js';
import { buildFixPrompt } from '../lib/fixprompt.js';

const dashFile = (cfg) => cfg.dashboardStatus || '/run/ezos-dashboard/status.json';
const DASH_MAX_STREAMS = 8;
const FIXALL_MIN_MS = 30_000;   // 「すべて対処」は 30 秒に 1 回まで
let fixallLast = 0;
const dashStreams = new Set();

// 変わっていなければ false、読めなければ null、読めたら { mtime, body }。
function dashRead(file, lastMtime) {
  let st;
  try { st = fs.statSync(file); } catch { return null; }
  if (lastMtime !== undefined && st.mtimeMs === lastMtime) return false;
  if (st.size > 4 * 1024 * 1024) return null;
  try { return { mtime: st.mtimeMs, body: fs.readFileSync(file, 'utf8') }; } catch { return null; }
}

function servePage({ req, res }) {
  if (!isAuthed(req)) { res.writeHead(302, { Location: '/' }).end(); return; }
  res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' });
  res.end(renderDashboard({ lang: langMode(req) }));
}

// ダッシュボードのページ。中身は dashboard.js が /api/dashboard(/stream)から組み立てる(ここは枠だけ)。
function renderDashboard({ lang }) {
  const dir = isRTL(lang) ? 'rtl' : 'ltr';
  return `<!doctype html>
<html lang="${esc(lang)}" dir="${dir}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex, nofollow">
<meta name="theme-color" content="#14161c">
<title>EZOS Dashboard</title>
<link rel="icon" href="/assets/favicon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/assets/dashboard.css">
</head>
<body class="dash">
<div id="dash-root"></div>
<script type="application/json" id="ez-config">${JSON.stringify({ authed: true, view: 'dashboard', lang, home: '' }).replace(/</g, '\\u003c')}</script>
<script src="/assets/boot.js"></script>
<script src="/assets/i18n.js"></script>
<script src="/assets/dashboard.js"></script>
</body>
</html>`;
}

// ダッシュボードの値(collector の JSON をそのまま返す)。stream は SSE で変わるたびに押し出す
function apiDashboard({ res, cfg }) {
  const d = dashRead(dashFile(cfg));
  if (!d) { sendJson(res, 503, { error: 'no data', hint: 'ezos-dashboard-collector' }); return; }
  res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
  res.end(d.body);
}

function apiStream({ req, res, cfg }) {
  if (dashStreams.size >= DASH_MAX_STREAMS) { sendJson(res, 429, { error: 'too many streams' }); return; }
  const file = dashFile(cfg);
  res.writeHead(200, { 'Content-Type': 'text/event-stream; charset=utf-8', 'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no' });
  let last = -1, ticks = 0;
  const push = () => {
    const d = dashRead(file, last);
    if (d === null) { if (ticks % 10 === 0) res.write('event: nodata\ndata: {}\n\n'); return; }
    if (d === false) { if (ticks % 10 === 0) res.write(': ping\n\n'); return; }
    last = d.mtime;
    res.write(`data: ${d.body.replace(/\n/g, '')}\n\n`);
  };
  const timer = setInterval(() => { ticks++; push(); }, 2000);
  // ログインの失効を拾えるよう 1 時間で切る(画面は自動でつなぎ直し、そのときに認証を確かめ直す)
  const life = setTimeout(() => res.end(), 3600 * 1000);
  dashStreams.add(res);
  req.on('close', () => { clearInterval(timer); clearTimeout(life); dashStreams.delete(res); });
  push();
}

// 「すべて対処」: サーバーが今の要対応を読み(画面から文面は受け取らない)、固定の文例だけで命令文を作って、
// 新しい端末の Claude に送る。端末はすぐ返し、命令文は Claude の入力待ちになってから送る。
async function apiFixall({ req, res, cfg }) {
  const now = Date.now();
  if (now - fixallLast < FIXALL_MIN_MS) { sendJson(res, 429, { error: 'too frequent' }); return; }
  const d = dashRead(dashFile(cfg));
  let prompt = null;
  try { prompt = d ? buildFixPrompt(JSON.parse(d.body)) : null; } catch { /* 読めなければ対象なし */ }
  if (!prompt) { sendJson(res, 409, { error: 'nothing to fix' }); return; }
  fixallLast = now;
  const term = addTerminal('すべて対処');
  await createSession(term.sid, path.join(HOME, 'workspace'), 'claude');
  audit(req, 'dashboard_fixall', { sid: term.sid, items: prompt.count, skipped: prompt.skipped });
  waitIdle(term.sid, 60_000)
    .then((idle) => (idle ? sendText(term.sid, prompt.text) : console.log(JSON.stringify({ t: new Date().toISOString(), fixall: 'not_idle', sid: term.sid }))))
    .catch((e) => console.log(JSON.stringify({ t: new Date().toISOString(), fixall: 'send_failed', sid: term.sid, err: String(e.message || e).slice(0, 100) })));
  sendJson(res, 200, { sid: term.sid, items: prompt.count });
}

export const routes = [
  { method: 'GET', path: '/dashboard', gate: 'open', handler: servePage },
  { method: 'GET', path: '/api/dashboard', gate: 'authed', handler: apiDashboard },
  { method: 'GET', path: '/api/dashboard/stream', gate: 'authed', handler: apiStream },
  { method: 'POST', path: '/api/dashboard/fixall', gate: 'authed', handler: apiFixall },
];
