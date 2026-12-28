// 画面まわりの経路: xterm.js などの vendor・静的アセット・マニュアル・トップページ。
import fs from 'node:fs';
import path from 'node:path';
import { ROOT, readJson } from '../lib/store.js';
import { REAL_ROOT } from '../lib/filemgr.js';
import { isAuthed } from '../lib/session.js';
import { esc, isRTL, langMode } from '../lib/http.js';

const PUBLIC_DIR = path.join(ROOT, 'public');

// xterm.js (node_modules から配信)
const VENDOR = {
  '/vendor/xterm.js': ['node_modules/@xterm/xterm/lib/xterm.js', 'text/javascript'],
  '/vendor/xterm.css': ['node_modules/@xterm/xterm/css/xterm.css', 'text/css'],
  '/vendor/addon-fit.js': ['node_modules/@xterm/addon-fit/lib/addon-fit.js', 'text/javascript'],
  '/vendor/addon-clipboard.js': ['node_modules/@xterm/addon-clipboard/lib/addon-clipboard.js', 'text/javascript'],
  '/vendor/addon-web-links.js': ['node_modules/@xterm/addon-web-links/lib/addon-web-links.js', 'text/javascript'],
};
const ASSET_TYPES = {
  '.css': 'text/css', '.js': 'text/javascript', '.svg': 'image/svg+xml',
  '.wav': 'audio/wav', '.mp3': 'audio/mpeg', '.png': 'image/png',
};

function serveVendor({ req, res, url }) {
  const [rel, type] = VENDOR[url.pathname];
  res.writeHead(200, { 'Content-Type': type + '; charset=utf-8', 'Cache-Control': 'max-age=86400' });
  fs.createReadStream(path.join(ROOT, rel)).pipe(res);
}

function serveAsset({ res, url }) {
  const file = path.join(PUBLIC_DIR, path.normalize(url.pathname.slice('/assets/'.length)));
  if (!file.startsWith(PUBLIC_DIR + path.sep) || !fs.existsSync(file)) {   // R-150: 区切り付きで境界を見る
    res.writeHead(404).end('not found');
    return;
  }
  res.writeHead(200, {
    'Content-Type': (ASSET_TYPES[path.extname(file)] || 'application/octet-stream') + '; charset=utf-8',
    'Cache-Control': 'no-cache',
  });
  fs.createReadStream(file).pipe(res);
}

// マニュアル(言語別HTML)。ログイン中のみ配信。実体は docs/manual/manual.<lang>.html
// (GitHub からクローンした場合は同ファイルを file:// で単体閲覧できる)。
function serveManual({ req, res, url }) {
  if (!isAuthed(req)) { res.writeHead(302, { Location: '/' }).end(); return; }
  const ql = url.searchParams.get('lang');
  const l = (ql === 'en' || ql === 'he') ? ql : 'ja';
  // ROOT は app/ ディレクトリ。マニュアルはリポジトリ直下の docs/manual にあるため親を辿る。
  const manualDir = path.join(ROOT, '..', 'docs', 'manual');
  const file = path.join(manualDir, `manual.${l}.html`);
  if (file.startsWith(manualDir) && fs.existsSync(file)) {
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-cache' });
    fs.createReadStream(file).pipe(res);
    return;
  }
  res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' }).end('manual not found');
}

function isMobileUA(ua) {
  return /iPhone|iPod|Windows Phone|webOS|BlackBerry|Android.+Mobile/i.test(ua || '');
}

// UA判定 + クッキー/クエリによる表示モード ('mobile' | 'desktop')
function viewMode(req, res, url) {
  const auto = isMobileUA(req.headers['user-agent']) ? 'mobile' : 'desktop';
  const q = url.searchParams.get('view');
  if (q === 'mobile' || q === 'desktop') {
    res.setHeader('Set-Cookie',
      `ezview=${q}; Path=/; Max-Age=31536000; Secure; SameSite=Lax`);
    return q;
  }
  if (q === 'auto') {
    res.setHeader('Set-Cookie', 'ezview=; Path=/; Max-Age=0; Secure; SameSite=Lax');
    return auto;
  }
  const m = /(?:^|;\s*)ezview=(mobile|desktop)/.exec(req.headers.cookie || '');
  return m ? m[1] : auto;
}

function servePage({ req, res, url }) {
  const view = viewMode(req, res, url);
  const lang = langMode(req);
  const authed = isAuthed(req);
  const hasCreds = readJson('credentials.json', []).length > 0;
  res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' });
  res.end(renderPage({ authed, view, lang, hasCreds }));
}

function renderPage({ authed, view, lang, hasCreds }) {
  const bodyClass = `view-${view} ${authed ? 'authed' : 'anon'}`;
  const loginHtml = `
  <div class="login-wrap"><div class="login-box">
    <h1>🖊 EZOS</h1>
    <p class="sub" data-i18n="login.sub">Claude を Web から使う</p>
    ${hasCreds ? `
      <button id="btn-login" class="btn primary big" data-i18n="login.loginBtn">🔑 パスキーでログイン</button>
      <p class="hint" data-i18n="login.loginHint">1Passwordなどに保存したパスキーで認証します</p>
      <details class="setup-details">
        <summary data-i18n="login.addSummary">新しい端末のパスキーを追加登録する</summary>
        <input id="setup-key" type="password" placeholder="セットアップキー" data-i18n-ph="login.setupKeyPh" autocomplete="off">
        <input id="reg-label" type="text" placeholder="端末名 (例: iPhone)" data-i18n-ph="login.deviceNamePh" autocomplete="off">
        <button id="btn-register" class="btn" data-i18n="login.registerBtn">パスキーを登録</button>
      </details>
    ` : `
      <p class="sub" data-i18n="login.firstSetup">初期セットアップ: 最初のパスキーを登録してください</p>
      <input id="setup-key" type="password" placeholder="セットアップキー" data-i18n-ph="login.setupKeyPh" autocomplete="off">
      <input id="reg-label" type="text" placeholder="端末名 (例: メインPC)" data-i18n-ph="login.deviceNamePhFirst" autocomplete="off">
      <button id="btn-register" class="btn primary big" data-i18n="login.registerBtnBig">🔐 パスキーを登録</button>
      <p class="hint" data-i18n="login.setupKeyHint">セットアップキーはサーバーの setup.js 実行時に表示されたものです</p>
    `}
    <p id="login-msg" class="err" hidden></p>
  </div></div>`;

  const termHtml = `
  <div id="term-app">
    <header id="term-bar">
      <button id="mode-cycle" class="mode-cycle" title="EZterminal / EZbrowser / EZeditor 切替" data-i18n-title="header.modeCycle" data-tip="help.modeCycle" aria-label="モード切替"></button>
      <div id="term-tabs"><button id="btn-add-tab" title="新しいターミナル" data-i18n-title="header.newTerminal" data-tip="help.newTerminal">＋</button></div>
      <span class="spacer"></span>
      <div id="usage-widget" hidden data-tip="help.usage"></div>
      <span id="conn-state" class="dot off" title="ターミナル接続状態" data-i18n-title="header.connState" data-tip="help.connState"></span>
      <div class="tb-actions">
        <button id="btn-reconnect" class="btn small" title="ページを再読込" data-i18n-title="header.reload" aria-label="再読込" hidden>🔄</button>
        <a id="btn-dashboard" class="btn small" href="/dashboard" target="ezos-dashboard" rel="noopener" title="ダッシュボード" data-i18n-title="dash.open" data-tip="help.dashboard" aria-label="ダッシュボード" data-i18n-aria="dash.open">📊</a>
        <button id="btn-menu" class="btn small" title="メニュー" data-i18n-title="menu.title" data-tip="help.menu" aria-label="メニュー" data-i18n-aria="menu.open">☰</button>
      </div>
    </header>

    <div id="term-main">
      <div id="terminals"></div>
      <div id="ez-browser" hidden></div>
      <div id="ez-editor" hidden></div>
    </div>
  </div>`;


  return `<!DOCTYPE html>
<html lang="${esc(lang)}"${isRTL(lang) ? ' dir="rtl"' : ''}>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex, nofollow">
<meta name="theme-color" content="#14161c">
<title>EZOS</title>
<link rel="icon" href="/assets/favicon.svg" type="image/svg+xml">
<link rel="apple-touch-icon" href="/assets/favicon.svg">
<link rel="stylesheet" href="/assets/app.css">
${authed ? '<link rel="stylesheet" href="/assets/ezeditor.css"><link rel="stylesheet" href="/vendor/xterm.css">' : ''}
</head>
<body class="${esc(bodyClass)}">
${authed ? termHtml : loginHtml}
<script type="application/json" id="ez-config">${JSON.stringify({ authed, view, lang, home: authed ? REAL_ROOT : '' }).replace(/</g, '\\u003c')}</script>
<script src="/assets/boot.js"></script>
<script src="/assets/i18n.js"></script>
<script src="/assets/tooltip.js"></script>
${authed
    ? '<script src="/vendor/xterm.js"></script><script src="/vendor/addon-fit.js"></script><script src="/vendor/addon-clipboard.js"></script><script src="/vendor/addon-web-links.js"></script><script src="/assets/term-sound.js"></script><script src="/assets/term-copy.js"></script><script src="/assets/term-mic.js"></script><script src="/assets/term-filelinks.js"></script><script src="/assets/term-usage.js"></script><script src="/assets/term.js"></script><script src="/assets/ezhl.js"></script><script src="/assets/ezeditor.js"></script><script src="/assets/ezbrowser.js"></script><script src="/assets/menu.js"></script>'
    : '<script src="/assets/app.js"></script>'}
</body>
</html>`;
}

export const routes = [
  ...Object.keys(VENDOR).map((p) => ({ method: 'ANY', path: p, gate: 'open', handler: serveVendor })),
  { method: 'ANY', path: { prefix: '/assets/' }, gate: 'open', handler: serveAsset },
  { method: 'GET', path: '/manual', gate: 'open', handler: serveManual },
  { method: 'GET', path: '/', gate: 'open', handler: servePage },
];
