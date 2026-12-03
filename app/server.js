// EZOS サーバー: パスキー認証 + Claude Code チャット
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import net from 'node:net';
import { Transform } from 'node:stream';
import { pipeline } from 'node:stream/promises';
import {
  generateRegistrationOptions,
  verifyRegistrationResponse,
  generateAuthenticationOptions,
  verifyAuthenticationResponse,
} from '@simplewebauthn/server';
import { ROOT, readJson, writeJson, removeJson, loadConfig } from './lib/store.js';
import { runClaude } from './lib/claude.js';
import { createTermServer } from './lib/term.js';
import { getStates, sendKey, getTitles, getCwd, createSession } from './lib/termstate.js';
import { getCodeBlocks } from './lib/codeblocks.js';
import { listTerminals, addTerminal, removeTerminal } from './lib/terminals.js';
import { checkUpdate, startUpdate, updateStatus } from './lib/update.js';
import { HOME, hasCommand } from './lib/env.js';
import { REAL_ROOT, HttpError, safePath, childPath, childPathNoFollow, isTextFile, statEntry } from './lib/filemgr.js';
import { AUTH_TTL_MS, REAUTH_WINDOW_MS, hashToken, pruneTokens, newToken, resolveSession } from './lib/authtokens.js';

const cfg = loadConfig();
const PUBLIC_DIR = path.join(ROOT, 'public');

/* ---------------- 認証まわり ---------------- */

// 認証トークンの期限・ハッシュ等の純粋ロジックは ./lib/authtokens.js(単体テスト可)。
// challenge は短命なのでメモリ保持でよい
const challenges = new Map(); // id -> { challenge, purpose, expires }

const CHALLENGE_MAX = 500;   // R-052: ログイン前に無制限に積まれないよう上限(超えたら最古を捨てる)

function newChallengeId(challenge, purpose) {
  const id = randomUUID();
  for (const [k, v] of challenges) {
    if (v.expires < Date.now()) challenges.delete(k);
  }
  while (challenges.size >= CHALLENGE_MAX) challenges.delete(challenges.keys().next().value);
  challenges.set(id, { challenge, purpose, expires: Date.now() + 5 * 60 * 1000 });
  return id;
}

// R-052/R-117: 送信元 IP。EZOS は Caddy(docker の私設網)から届くので、その時だけ X-Real-IP /
// X-Forwarded-For(先頭)を IP として正しい値に限り信用する。それ以外は TCP の接続元。
function clientIp(req) {
  const remote = String(req.socket?.remoteAddress || '').replace(/^::ffff:/, '');
  const viaProxy = remote === '127.0.0.1' || remote === '::1' || /^172\.(1[6-9]|2\d|3[01])\./.test(remote);
  const cand = viaProxy
    ? (String(req.headers['x-real-ip'] || '').trim() || String(req.headers['x-forwarded-for'] || '').split(',')[0].trim())
    : '';
  return cand && net.isIP(cand) ? cand : remote;
}

// R-052: ログイン前 API(options/verify)の送信元ごとの回数制限(1 分 20 回)。
const preAuthHits = new Map();   // ip -> [ms...]
function preAuthRateOk(req, max = 20, windowMs = 60_000) {
  const ip = clientIp(req);
  const now = Date.now();
  const hist = (preAuthHits.get(ip) || []).filter((t) => now - t < windowMs);
  if (hist.length >= max) { preAuthHits.set(ip, hist); return false; }
  hist.push(now); preAuthHits.set(ip, hist);
  if (preAuthHits.size > 2000) {
    for (const [k, v] of preAuthHits) if (!v.length || now - v[v.length - 1] > windowMs) preAuthHits.delete(k);
  }
  return true;
}

// R-117: 監査の記録(1 行 JSON を journald へ)。ログイン・パスキー・ファイル操作・更新の適用。
function audit(req, event, extra = {}) {
  try {
    console.log(JSON.stringify({ t: new Date().toISOString(), audit: event, ip: clientIp(req), ...extra }));
  } catch { /* 記録の失敗で処理は止めない */ }
}

function takeChallenge(id, purpose) {
  const c = challenges.get(id);
  challenges.delete(id);
  if (!c || c.purpose !== purpose || c.expires < Date.now()) return null;
  return c.challenge;
}

function getAuthTokens() {
  return readJson('auth_tokens.json', {});
}

function issueAuthToken() {
  const tokens = pruneTokens(getAuthTokens());
  const now = Date.now();
  const token = newToken();
  tokens[hashToken(token)] = { abs: now + AUTH_TTL_MS, seen: now };
  writeJson('auth_tokens.json', tokens);
  return token;   // 生トークンを Cookie に入れる。保存されるのはハッシュだけ
}

// Cookie から現在のセッション記録を引く。無効なら null。
// 旧形式(平文キー)のセッションは、使用時にハッシュ形式へ無停止で移行する(ログアウトさせない)。
function sessionFromReq(req) {
  // R-054: __Host- 接頭辞(Secure・Path=/・Domain なしをブラウザが強制)。旧名 ezsess も当面は読む
  const ck = req.headers.cookie || '';
  const m = /(?:^|;\s*)__Host-ezsess=([^;]+)/.exec(ck) || /(?:^|;\s*)ezsess=([^;]+)/.exec(ck);
  if (!m) return null;
  const tokens = getAuthTokens();
  const s = resolveSession(tokens, m[1]);
  if (!s) return null;
  if (s.migrated) writeJson('auth_tokens.json', tokens);
  return { key: s.key, rec: s.rec, tokens };
}

function isAuthed(req) {
  const s = sessionFromReq(req);
  if (!s) return false;
  const now = Date.now();
  // 無操作失効の基準(seen)を滑らせる。書き込み過多を避けるため1時間ごとに間引く。
  if (!s.rec.seen || now - s.rec.seen > 3600 * 1000) {
    s.rec.seen = now;
    writeJson('auth_tokens.json', s.tokens);
  }
  return true;
}

// R-026: いま再認証済みか(パスキーの追加・削除の直前に通す)。
function reauthFresh(req) {
  const s = sessionFromReq(req);
  return !!(s && s.rec.reauthAt && Date.now() - s.rec.reauthAt < REAUTH_WINDOW_MS);
}

// R-026: 認証イベントを ntfy で知らせる(best-effort。watchdog と同じ設定を使い、無ければ沈黙)。
let _ntfyConf;
function ntfyConf() {
  if (_ntfyConf !== undefined) return _ntfyConf;
  _ntfyConf = null;
  try {
    const txt = fs.readFileSync('/etc/service-watchdog.conf', 'utf8');
    const url = /^\s*NTFY_URL\s*=\s*"?([^"#\s]+)/m.exec(txt);
    const topic = /^\s*NTFY_TOPIC\s*=\s*"?([^"#\s]+)/m.exec(txt);
    if (url && topic) _ntfyConf = { url: url[1].replace(/\/$/, ''), topic: topic[1] };
  } catch { /* 設定が無ければ通知しない */ }
  return _ntfyConf;
}
function notifyAuth(message, priority = 'default', tags = 'key') {
  const c = ntfyConf();
  if (!c) return;
  try {
    fetch(`${c.url}/${c.topic}`, {
      method: 'POST',
      headers: { Title: 'EZOS auth', Tags: tags, Priority: priority },
      body: String(message),
      signal: AbortSignal.timeout(6000),
    }).catch(() => {});
  } catch { /* fetch 不可等は無視 */ }
}

// EZOS 追加策 B (2026-11-13): 通知に「どこから・どの端末・どのパスキーで」を入れ、初めての端末からの
// ログインと、認証の失敗の連続を高優先で知らせる(乗っ取りに分単位で気づくため)。
function deviceSummary(req) {
  const ua = String(req.headers['user-agent'] || '');
  const os = /Windows/.test(ua) ? 'Windows' : /iPhone|iPad/.test(ua) ? 'iOS' : /Android/.test(ua) ? 'Android'
    : /Mac OS X/.test(ua) ? 'macOS' : /CrOS/.test(ua) ? 'ChromeOS' : /Linux/.test(ua) ? 'Linux' : '不明OS';
  const br = /Edg\//.test(ua) ? 'Edge' : /OPR\//.test(ua) ? 'Opera' : /Chrome\//.test(ua) ? 'Chrome'
    : /Firefox\//.test(ua) ? 'Firefox' : /Safari\//.test(ua) ? 'Safari' : '不明ブラウザ';
  return `${os} / ${br}`;
}
function authContextLines(req, extra = {}) {
  const lines = [`IP: ${clientIp(req)}`, `端末: ${deviceSummary(req)}`];
  if (extra.passkey) lines.push(`パスキー: ${extra.passkey}`);
  lines.push(new Date().toLocaleString('ja-JP', { timeZone: 'Asia/Tokyo' }));
  return lines.join('\n');
}
// 端末(OS/ブラウザ)×パスキーの組を覚え、初めての組からのログインを見分ける
function rememberDevice(req, passkeyId) {
  const key = `${deviceSummary(req)}|${String(passkeyId || '').slice(0, 8)}`;
  const seen = readJson('seen_devices.json', {});
  const first = !seen[key];
  const now = Date.now();
  seen[key] = { first: seen[key]?.first || now, last: now, count: (seen[key]?.count || 0) + 1 };
  writeJson('seen_devices.json', seen);
  return first;
}
// 認証の失敗の連続(10 分で 5 回以上)を、送信元ごとに 1 時間に 1 回まで知らせる
const authFails = new Map();      // ip -> [ms...]
const authFailNotified = new Map(); // ip -> ms
function noteAuthFailure(req, kind) {
  const ip = clientIp(req);
  const now = Date.now();
  const hist = (authFails.get(ip) || []).filter((t) => now - t < 10 * 60_000);
  hist.push(now); authFails.set(ip, hist);
  if (hist.length >= 5 && now - (authFailNotified.get(ip) || 0) > 60 * 60_000) {
    authFailNotified.set(ip, now);
    notifyAuth(`⚠ EZOS: 認証の失敗が続いています(10 分で ${hist.length} 回・最後は ${kind})\n${authContextLines(req)}`, 'high', 'rotating_light');
  }
  if (authFails.size > 2000) {
    for (const [k, v] of authFails) if (!v.length || now - v[v.length - 1] > 10 * 60_000) authFails.delete(k);
  }
}

function getCredentials() {
  return readJson('credentials.json', []);
}

/* ---------------- 会話ストレージ ---------------- */

function getConversations() {
  return readJson('conversations.json', []);
}

// conversations.json は関連APIごとに丸ごとメモリへ読み込まれる正本なので、際限なく
// 膨らむと(特に Claude の長大な出力や巨大な貼り付けで)そのままヒープを圧迫する。
// 保存のたびに次の3段で上限をかけ、常駐サイズを一定に保つ。UIの表示履歴を削るだけで、
// Claude 側の会話継続(claudeSessionId 経由)には影響しない。
const MAX_MSG_CHARS = 200 * 1024;   // 1メッセージあたりの保持文字数(巨大出力/貼り付けの丸め)
const MAX_MSGS_PER_CONV = 400;      // 1会話で保持する直近メッセージ数
const MAX_CONVS = 100;              // 保持する会話数(古いものから間引く)

function trimConversations(list) {
  const recent = list
    .slice()
    .sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0))
    .slice(0, MAX_CONVS);
  for (const conv of recent) {
    if (!Array.isArray(conv.messages)) continue;
    if (conv.messages.length > MAX_MSGS_PER_CONV) {
      conv.messages = conv.messages.slice(-MAX_MSGS_PER_CONV);
    }
    for (const m of conv.messages) {
      if (typeof m.text === 'string' && m.text.length > MAX_MSG_CHARS) {
        m.text = m.text.slice(0, MAX_MSG_CHARS) + '\n…(省略: 表示履歴を短縮しました)';
      }
    }
  }
  return recent;
}

function saveConversations(list) {
  writeJson('conversations.json', trimConversations(list));
}

/* ---------------- HTTPユーティリティ ---------------- */

function sendJson(res, code, data) {
  const body = JSON.stringify(data);
  res.writeHead(code, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
  });
  res.end(body);
}

async function readBody(req, limit = 1024 * 1024) {
  return new Promise((resolve, reject) => {
    let size = 0;
    const chunks = [];
    req.on('data', (c) => {
      size += c.length;
      if (size > limit) {
        reject(new Error('body too large'));
        req.destroy();
        return;
      }
      chunks.push(c);
    });
    req.on('end', () => {
      try {
        resolve(JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}'));
      } catch {
        resolve({});
      }
    });
    req.on('error', reject);
  });
}

// 生バイトのボディを Buffer で読む(ファイルアップロード用)。上限超過は 'body too large' で reject
const UPLOAD_MAX_BYTES = 100 * 1024 * 1024;   // R-120: 1 ファイル上限 100MB(ディスクへ直接流す)
const UPLOAD_MAX_CONCURRENT = 3;              // R-120: 同時アップロード数
let uploadsInFlight = 0;

async function readRawBody(req, limit = 25 * 1024 * 1024) {
  return new Promise((resolve, reject) => {
    let size = 0;
    const chunks = [];
    req.on('data', (c) => {
      size += c.length;
      if (size > limit) { reject(new Error('body too large')); req.destroy(); return; }
      chunks.push(c);
    });
    req.on('end', () => resolve(Buffer.concat(chunks)));
    req.on('error', reject);
  });
}

// dir配下に base 名で衝突しない安全なパスを返す(new→new-2, foo.txt→foo-2.txt ...)
async function uniqueChild(dir, base) {
  const ext = path.extname(base);
  const stem = ext ? base.slice(0, -ext.length) : base;
  for (let i = 1; i < 1000; i += 1) {
    const name = i === 1 ? base : `${stem}-${i}${ext}`;
    const dest = await childPath(dir, name, { mustExist: false });
    try { await fs.promises.access(dest); } catch { return dest; } // 存在しなければ採用
  }
  throw new HttpError(409, '名前が重複しています');
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function isMobileUA(ua) {
  return /iPhone|iPod|Windows Phone|webOS|BlackBerry|Android.+Mobile/i.test(ua || '');
}

// 表示言語 ('ja' | 'en' | 'he')。ezlang cookie(設定ビュー/メニューで保存)由来、既定は ja
function langMode(req) {
  const m = /(?:^|;\s*)ezlang=(ja|en|he)/.exec(req.headers.cookie || '');
  return m ? m[1] : 'ja';
}
// ヘブライ語など右横書き(RTL)言語かどうか
function isRTL(lang) { return lang === 'he'; }
// リクエスト言語に応じてサーバー側メッセージ(主に認証フローのエラー)を出し分ける。
// he(ヘブライ語)を含む非日本語は英語にフォールバックする。
function L(req, ja, en) { return langMode(req) === 'ja' ? ja : en; }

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

/* ---------------- ダッシュボード(2026-12-04) ---------------- */

// root で動く ops/dashboard/ezos-dashboard-collector.py が数秒ごとに書く。EZOS は読むだけ。
const DASH_FILE = cfg.dashboardStatus || '/run/ezos-dashboard/status.json';
const DASH_MAX_STREAMS = 8;
const dashStreams = new Set();
// 変わっていなければ false、読めなければ null、読めたら { mtime, body }。
function dashRead(lastMtime) {
  let st;
  try { st = fs.statSync(DASH_FILE); } catch { return null; }
  if (lastMtime !== undefined && st.mtimeMs === lastMtime) return false;
  if (st.size > 4 * 1024 * 1024) return null;
  try { return { mtime: st.mtimeMs, body: fs.readFileSync(DASH_FILE, 'utf8') }; } catch { return null; }
}

/* ---------------- 実行中チャットの管理 ---------------- */

const running = new Map(); // convId -> { kill }

/* ---------------- サーバー ---------------- */

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, `http://localhost`);
  const p = url.pathname;

  try {
    // xterm.js (node_modules から配信)
    const vendor = {
      '/vendor/xterm.js': ['node_modules/@xterm/xterm/lib/xterm.js', 'text/javascript'],
      '/vendor/xterm.css': ['node_modules/@xterm/xterm/css/xterm.css', 'text/css'],
      '/vendor/addon-fit.js': ['node_modules/@xterm/addon-fit/lib/addon-fit.js', 'text/javascript'],
      '/vendor/addon-clipboard.js': ['node_modules/@xterm/addon-clipboard/lib/addon-clipboard.js', 'text/javascript'],
      '/vendor/addon-web-links.js': ['node_modules/@xterm/addon-web-links/lib/addon-web-links.js', 'text/javascript'],
    };
    if (vendor[p]) {
      const [rel, type] = vendor[p];
      res.writeHead(200, { 'Content-Type': type + '; charset=utf-8', 'Cache-Control': 'max-age=86400' });
      fs.createReadStream(path.join(ROOT, rel)).pipe(res);
      return;
    }

    // 静的アセット
    if (p.startsWith('/assets/')) {
      const file = path.join(PUBLIC_DIR, path.normalize(p.slice('/assets/'.length)));
      if (!file.startsWith(PUBLIC_DIR + path.sep) || !fs.existsSync(file)) {   // R-150: 区切り付きで境界を見る
        res.writeHead(404).end('not found');
        return;
      }
      const types = {
        '.css': 'text/css', '.js': 'text/javascript', '.svg': 'image/svg+xml',
        '.wav': 'audio/wav', '.mp3': 'audio/mpeg', '.png': 'image/png',
      };
      res.writeHead(200, {
        'Content-Type': (types[path.extname(file)] || 'application/octet-stream') + '; charset=utf-8',
        'Cache-Control': 'no-cache',
      });
      fs.createReadStream(file).pipe(res);
      return;
    }

    // マニュアル(言語別HTML)。ログイン中のみ配信。実体は docs/manual/manual.<lang>.html
    // (GitHub からクローンした場合は同ファイルを file:// で単体閲覧できる)。
    if (p === '/manual' && req.method === 'GET') {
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
      return;
    }

    // ダッシュボード(2026-12-04): 運用しているサービスの健全性を絵で見せる(見るだけ・ログイン中のみ)。
    // 値は root で動く ezos-dashboard-collector(ops/dashboard)が DASHBOARD_STATUS に書いた JSON を読むだけ(AI は使わない)。
    if (p === '/dashboard' && req.method === 'GET') {
      if (!isAuthed(req)) { res.writeHead(302, { Location: '/' }).end(); return; }
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' });
      res.end(renderDashboard({ lang: langMode(req) }));
      return;
    }

    // トップページ
    if (p === '/' && req.method === 'GET') {
      const view = viewMode(req, res, url);
      const lang = langMode(req);
      const authed = isAuthed(req);
      const hasCreds = getCredentials().length > 0;
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' });
      res.end(renderPage({ authed, view, lang, hasCreds }));
      return;
    }

    // ---- API ----
    if (!p.startsWith('/api/')) {
      res.writeHead(404).end('not found');
      return;
    }

    // CSRF対策: POSTは独自ヘッダー必須
    if (req.method === 'POST' && req.headers['x-requested-with'] !== 'ezos') {
      sendJson(res, 400, { error: 'bad request' });
      return;
    }

    /* --- 認証不要のAPI --- */

    if (p === '/api/reg-options' && req.method === 'POST') {
      if (!preAuthRateOk(req)) { sendJson(res, 429, { error: L(req, '試行が多すぎます。しばらく待ってからやり直してください', 'Too many attempts. Please wait and try again.') }); return; }
      const body = await readBody(req);
      if (!isAuthed(req)) {
        // 未認証での新規登録は、SSHで開いた「登録ウィンドウ」(data/reg-window.json)が
        // 有効な間だけ許可する。ウィンドウは bin/open-register.js が時限・使い捨ての
        // ワンタイムキー付きで発行し、登録成功時(reg-verify)に消費される。ファイルは
        // 毎回ディスクから読むので、稼働中サーバーを再起動せずに解錠が反映される。
        const w = readJson('reg-window.json', null);
        const open = w && typeof w.expires === 'number' && w.expires > Date.now();
        if (!open || !w.key || body.setupKey !== w.key) {
          await new Promise((r) => setTimeout(r, 1500));
          sendJson(res, 403, { error: L(req, '登録は現在受け付けていません(サーバーで open-register を実行してください)', 'Registration is currently closed (run open-register on the server).') });
          return;
        }
      } else if (!reauthFresh(req)) {
        // R-026: ログイン済みユーザーがパスキーを追加するときは直前の再認証を要求する。
        sendJson(res, 401, { error: L(req, '再認証が必要です', 'Re-authentication required.'), reauth: true });
        return;
      }
      const creds = getCredentials();
      const options = await generateRegistrationOptions({
        rpName: 'EZOS',
        rpID: cfg.rpID,
        userName: cfg.userName,
        attestationType: 'none',
        excludeCredentials: creds.map((c) => ({ id: c.id })),
        authenticatorSelection: {
          residentKey: 'required',
          userVerification: 'required',
        },
      });
      const challengeId = newChallengeId(options.challenge, 'reg');
      sendJson(res, 200, { options, challengeId });
      return;
    }

    if (p === '/api/reg-verify' && req.method === 'POST') {
      if (!preAuthRateOk(req)) { sendJson(res, 429, { error: L(req, '試行が多すぎます。しばらく待ってからやり直してください', 'Too many attempts. Please wait and try again.') }); return; }
      const body = await readBody(req);
      // R-026: ログイン済みでの追加は再認証を要求(未認証=登録ウィンドウ経由はウィンドウが認可)。
      if (isAuthed(req) && !reauthFresh(req)) {
        sendJson(res, 401, { error: L(req, '再認証が必要です', 'Re-authentication required.'), reauth: true });
        return;
      }
      const challenge = takeChallenge(body.challengeId, 'reg');
      if (!challenge) {
        sendJson(res, 400, { error: L(req, 'チャレンジが無効です。やり直してください', 'Challenge is invalid. Please try again.') });
        return;
      }
      let verification;
      try {
        verification = await verifyRegistrationResponse({
          response: body.attResp,
          expectedChallenge: challenge,
          expectedOrigin: cfg.origin,
          expectedRPID: cfg.rpID,
          requireUserVerification: true,
        });
      } catch (e) {
        console.error('[auth] registration failed:', e.message);
        audit(req, 'passkey_register_fail');
        noteAuthFailure(req, 'パスキー登録');
        sendJson(res, 400, { error: L(req, '登録に失敗しました。やり直してください', 'Registration failed. Please try again.') });
        return;
      }
      if (!verification.verified) {
        sendJson(res, 400, { error: L(req, '検証に失敗しました', 'Verification failed.') });
        return;
      }
      const { credential } = verification.registrationInfo;
      const creds = getCredentials();
      creds.push({
        id: credential.id,
        publicKey: Buffer.from(credential.publicKey).toString('base64'),
        counter: credential.counter,
        transports: body.attResp?.response?.transports ?? [],
        label: String(body.label || '').slice(0, 60) || `passkey-${new Date().toISOString().slice(0, 10)}`,
        createdAt: Date.now(),
      });
      writeJson('credentials.json', creds);
      // 未認証(=登録ウィンドウ経由)の登録が成立したら、ウィンドウを単回消費して閉じる。
      // 認証済みユーザーの端末追加時はウィンドウを使っていないので触らない。
      if (!isAuthed(req)) removeJson('reg-window.json');
      audit(req, 'passkey_register', { passkey: credential.id.slice(0, 8), viaWindow: !isAuthed(req) });
      rememberDevice(req, credential.id);
      notifyAuth(`🔑 EZOS: パスキーを登録しました${isAuthed(req) ? '' : '(登録ウィンドウ経由)'}\n${authContextLines(req, { passkey: creds[creds.length - 1].label })}`, 'high');
      const token = issueAuthToken();
      res.setHeader('Set-Cookie',
        `__Host-ezsess=${token}; Path=/; Max-Age=${AUTH_TTL_MS / 1000}; HttpOnly; Secure; SameSite=Lax`);
      sendJson(res, 200, { ok: true });
      return;
    }

    if (p === '/api/login-options' && req.method === 'POST') {
      if (!preAuthRateOk(req)) { sendJson(res, 429, { error: L(req, '試行が多すぎます。しばらく待ってからやり直してください', 'Too many attempts. Please wait and try again.') }); return; }
      const creds = getCredentials();
      if (!creds.length) {
        sendJson(res, 404, { error: L(req, 'パスキーが未登録です', 'No passkey is registered.') });
        return;
      }
      const options = await generateAuthenticationOptions({
        rpID: cfg.rpID,
        userVerification: 'required',
        // R-116: allowCredentials を返さない(ログイン前にクレデンシャル ID を列挙させない。登録時に
        // residentKey=required なので、ブラウザ側が自分で該当のパスキーを見つけられる)
      });
      const challengeId = newChallengeId(options.challenge, 'auth');
      sendJson(res, 200, { options, challengeId });
      return;
    }

    if (p === '/api/login-verify' && req.method === 'POST') {
      if (!preAuthRateOk(req)) { sendJson(res, 429, { error: L(req, '試行が多すぎます。しばらく待ってからやり直してください', 'Too many attempts. Please wait and try again.') }); return; }
      const body = await readBody(req);
      const challenge = takeChallenge(body.challengeId, 'auth');
      if (!challenge) {
        sendJson(res, 400, { error: L(req, 'チャレンジが無効です。やり直してください', 'Challenge is invalid. Please try again.') });
        return;
      }
      const creds = getCredentials();
      const cred = creds.find((c) => c.id === body.authResp?.id);
      if (!cred) {
        sendJson(res, 403, { error: L(req, '未知のパスキーです', 'Unknown passkey.') });
        return;
      }
      let verification;
      try {
        verification = await verifyAuthenticationResponse({
          response: body.authResp,
          expectedChallenge: challenge,
          expectedOrigin: cfg.origin,
          expectedRPID: cfg.rpID,
          requireUserVerification: true,
          credential: {
            id: cred.id,
            publicKey: Buffer.from(cred.publicKey, 'base64'),
            counter: cred.counter,
            transports: cred.transports,
          },
        });
      } catch (e) {
        console.error('[auth] login failed:', e.message);
        audit(req, 'login_fail');
        noteAuthFailure(req, 'ログイン');
        sendJson(res, 403, { error: L(req, 'ログインに失敗しました。やり直してください', 'Login failed. Please try again.') });
        return;
      }
      if (!verification.verified) {
        sendJson(res, 403, { error: L(req, '検証に失敗しました', 'Verification failed.') });
        return;
      }
      cred.counter = verification.authenticationInfo.newCounter;
      writeJson('credentials.json', creds);
      audit(req, 'login_ok', { passkey: cred.id.slice(0, 8) });
      {
        const first = rememberDevice(req, cred.id);
        notifyAuth(`${first ? '🆕 ' : ''}EZOS にログインしました${first ? '(初めての端末)' : ''}\n${authContextLines(req, { passkey: cred.label || cred.id.slice(0, 8) })}`,
          first ? 'high' : 'default');
      }
      const token = issueAuthToken();
      res.setHeader('Set-Cookie',
        `__Host-ezsess=${token}; Path=/; Max-Age=${AUTH_TTL_MS / 1000}; HttpOnly; Secure; SameSite=Lax`);
      sendJson(res, 200, { ok: true });
      return;
    }

    /* --- ここからログイン必須 --- */

    if (!isAuthed(req)) {
      sendJson(res, 401, { error: L(req, 'ログインが必要です', 'Login required.') });
      return;
    }

    if (p === '/api/logout' && req.method === 'POST') {
      // R-025: Cookie を消すだけでなくサーバー側のトークンも失効させる(漏れた Cookie を無効化)。
      const s = sessionFromReq(req);
      if (s) { delete s.tokens[s.key]; writeJson('auth_tokens.json', s.tokens); }
      audit(req, 'logout');
      res.setHeader('Set-Cookie', ['__Host-ezsess=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax', 'ezsess=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax']);
      sendJson(res, 200, { ok: true });
      return;
    }

    // R-025: すべての端末からログアウト(全トークンを失効)。
    if (p === '/api/logout-all' && req.method === 'POST') {
      writeJson('auth_tokens.json', {});
      audit(req, 'logout_all');
      res.setHeader('Set-Cookie', ['__Host-ezsess=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax', 'ezsess=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax']);
      sendJson(res, 200, { ok: true });
      return;
    }

    // R-026: パスキーの追加・削除の前に再認証する(セッションを奪われても勝手に鍵を足せない)。
    if (p === '/api/reauth-options' && req.method === 'POST') {
      if (!preAuthRateOk(req)) { sendJson(res, 429, { error: L(req, '試行が多すぎます。しばらく待ってからやり直してください', 'Too many attempts. Please wait and try again.') }); return; }
      const creds = getCredentials();
      if (!creds.length) {
        sendJson(res, 404, { error: L(req, 'パスキーが未登録です', 'No passkey is registered.') });
        return;
      }
      const options = await generateAuthenticationOptions({
        rpID: cfg.rpID,
        userVerification: 'required',
        // R-116: allowCredentials を返さない(ログイン前にクレデンシャル ID を列挙させない。登録時に
        // residentKey=required なので、ブラウザ側が自分で該当のパスキーを見つけられる)
      });
      const challengeId = newChallengeId(options.challenge, 'reauth');
      sendJson(res, 200, { options, challengeId });
      return;
    }

    if (p === '/api/reauth-verify' && req.method === 'POST') {
      if (!preAuthRateOk(req)) { sendJson(res, 429, { error: L(req, '試行が多すぎます。しばらく待ってからやり直してください', 'Too many attempts. Please wait and try again.') }); return; }
      const body = await readBody(req);
      const challenge = takeChallenge(body.challengeId, 'reauth');
      if (!challenge) {
        sendJson(res, 400, { error: L(req, 'チャレンジが無効です。やり直してください', 'Challenge is invalid. Please try again.') });
        return;
      }
      const creds = getCredentials();
      const cred = creds.find((c) => c.id === body.authResp?.id);
      if (!cred) {
        sendJson(res, 403, { error: L(req, '未知のパスキーです', 'Unknown passkey.') });
        return;
      }
      let verification;
      try {
        verification = await verifyAuthenticationResponse({
          response: body.authResp,
          expectedChallenge: challenge,
          expectedOrigin: cfg.origin,
          expectedRPID: cfg.rpID,
          requireUserVerification: true,
          credential: {
            id: cred.id,
            publicKey: Buffer.from(cred.publicKey, 'base64'),
            counter: cred.counter,
            transports: cred.transports,
          },
        });
      } catch (e) {
        console.error('[auth] re-auth failed:', e.message);
        audit(req, 'reauth_fail');
        noteAuthFailure(req, '再認証');
        sendJson(res, 403, { error: L(req, '再認証に失敗しました。やり直してください', 'Re-authentication failed. Please try again.') });
        return;
      }
      if (!verification.verified) {
        sendJson(res, 403, { error: L(req, '検証に失敗しました', 'Verification failed.') });
        return;
      }
      cred.counter = verification.authenticationInfo.newCounter;
      writeJson('credentials.json', creds);
      // 現在のセッションに再認証時刻を記録(REAUTH_WINDOW_MS だけパスキー操作を許可)。
      const s = sessionFromReq(req);
      if (s) { s.rec.reauthAt = Date.now(); writeJson('auth_tokens.json', s.tokens); }
      audit(req, 'reauth_ok');
      sendJson(res, 200, { ok: true });
      return;
    }

    // 登録済みパスキーの一覧(設定ビューのパスキー端末管理)。機微な公開鍵等は返さない。
    if (p === '/api/passkeys' && req.method === 'GET') {
      const list = getCredentials().map((c) => ({
        id: c.id, label: c.label || 'passkey', createdAt: c.createdAt || null,
      }));
      sendJson(res, 200, { passkeys: list });
      return;
    }

    // パスキー削除。締め出し防止のため最後の1件は削除させない。
    if (p === '/api/passkeys/delete' && req.method === 'POST') {
      // R-026: 削除の前に再認証(直近 REAUTH_WINDOW_MS 以内)を要求。
      if (!reauthFresh(req)) {
        sendJson(res, 401, { error: L(req, '再認証が必要です', 'Re-authentication required.'), reauth: true });
        return;
      }
      const body = await readBody(req);
      const creds = getCredentials();
      if (creds.length <= 1) {
        sendJson(res, 400, { error: '最後のパスキーは削除できません' });
        return;
      }
      const next = creds.filter((c) => c.id !== body.id);
      if (next.length === creds.length) {
        sendJson(res, 404, { error: '該当するパスキーがありません' });
        return;
      }
      writeJson('credentials.json', next);
      // R-025: パスキーを削除したら、現在のセッション以外を全部失効させる
      // (奪われたパスキー/セッションでの居座りを断ち切る)。
      const s = sessionFromReq(req);
      if (s) writeJson('auth_tokens.json', { [s.key]: s.rec });
      audit(req, 'passkey_delete', { passkey: String(body.id).slice(0, 8) });
      notifyAuth(`🗑 EZOS: パスキーを削除しました\n${authContextLines(req, { passkey: String(body.id).slice(0, 8) })}`, 'high');
      sendJson(res, 200, { ok: true });
      return;
    }

    // ダッシュボードの値(collector の JSON をそのまま返す)。stream は SSE で変わるたびに押し出す
    if (p === '/api/dashboard' && req.method === 'GET') {
      const d = dashRead();
      if (!d) { sendJson(res, 503, { error: 'no data', hint: 'ezos-dashboard-collector' }); return; }
      res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
      res.end(d.body);
      return;
    }
    if (p === '/api/dashboard/stream' && req.method === 'GET') {
      if (dashStreams.size >= DASH_MAX_STREAMS) { sendJson(res, 429, { error: 'too many streams' }); return; }
      res.writeHead(200, { 'Content-Type': 'text/event-stream; charset=utf-8', 'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no' });
      let last = -1, ticks = 0;
      const push = () => {
        const d = dashRead(last);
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
      return;
    }

    if (p === '/api/status' && req.method === 'GET') {
      // Claude Codeのログイン状態を軽く確認 (credentialsファイルの存在で判定)
      const loggedIn = fs.existsSync(path.join(HOME, '.claude', '.credentials.json'));
      sendJson(res, 200, { claudeLoggedIn: loggedIn });
      return;
    }

    /* --- 自己更新 (GitHub の最新版を確認 → git pull → 再起動) --- */
    if (p === '/api/update/check' && req.method === 'GET') {
      sendJson(res, 200, await checkUpdate({ force: url.searchParams.get('force') === '1' }));
      return;
    }
    if (p === '/api/update/status' && req.method === 'GET') {
      sendJson(res, 200, updateStatus());
      return;
    }
    if (p === '/api/update/apply' && req.method === 'POST') {
      const body = await readBody(req);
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
      return;
    }

    /* --- Claude 使用量 (statusLine フックが data/usage.json へ書き込む) --- */
    if (p === '/api/usage' && req.method === 'GET') {
      const u = readJson('usage.json', null);
      sendJson(res, 200, { usage: u, now: Math.floor(Date.now() / 1000) });
      return;
    }

    /* --- EZeditor で開いているファイル一覧(全デバイス共有・永続) --- */
    // 端末タブと同じく「サーバーが正本」。どの端末で開いても同じ開き状態を引き継げる。
    if (p === '/api/editor/state' && req.method === 'GET') {
      const st = readJson('editor.json', { open: [], active: null });
      sendJson(res, 200, { open: Array.isArray(st.open) ? st.open : [], active: st.active || null });
      return;
    }
    if (p === '/api/editor/state' && req.method === 'POST') {
      const body = await readBody(req, 256 * 1024);
      try {
        // 実在＆REAL_ROOT配下のファイルだけ残す(削除済み/範囲外/重複は捨てる)
        const wanted = Array.isArray(body.open) ? body.open.slice(0, 100) : [];
        const open = [];
        for (const pth of wanted) {
          try {
            const abs = await safePath(pth); // mustExist=true。実在＆境界内のみ通過
            const st = await fs.promises.stat(abs);
            if (st.isFile() && !open.includes(abs)) open.push(abs);
          } catch { /* 無効なパスはスキップ */ }
        }
        let active = null;
        if (body.active) { try { const a = await safePath(body.active); if (open.includes(a)) active = a; } catch { /* skip */ } }
        writeJson('editor.json', { open, active, updatedAt: Date.now() });
        sendJson(res, 200, { ok: true, open, active });
      } catch (e) { sendJson(res, e.status || 500, { error: e.message }); }
      return;
    }

    /* --- ターミナル一覧(全ブラウザ共有) + Claude状態 --- */

    // タブ構成 + 各ターミナルの状態をまとめて返す (全デバイスで同一)
    // タイトルは各ターミナルの現在ディレクトリ名 (cdに追従)。
    // 同じディレクトリが複数あるときは workspace1, workspace2 と枝番を付ける
    if (p === '/api/term/view' && req.method === 'GET') {
      try {
        const [terminals, states, titles] = await Promise.all([listTerminals(), getStates(), getTitles()]);
        const bases = terminals.map((t) => titles[t.sid] || t.title);
        const counts = {};
        bases.forEach((b) => { counts[b] = (counts[b] || 0) + 1; });
        const seen = {};
        sendJson(res, 200, {
          terminals: terminals.map((t, i) => {
            const b = bases[i];
            let title = b;
            if (counts[b] > 1) { seen[b] = (seen[b] || 0) + 1; title = `${b}${seen[b]}`; }
            return { sid: t.sid, title, ...(states[t.sid] || { state: 'unknown' }) };
          }),
        });
      } catch (e) {
        sendJson(res, 500, { error: e.message });
      }
      return;
    }

    // 指定ターミナルの現在ディレクトリ(相対パスのファイルクリックをEZeditorで開く際の基準)
    if (p === '/api/term/cwd' && req.method === 'GET') {
      const cwd = await getCwd(url.searchParams.get('sid'));
      sendJson(res, 200, { cwd: cwd || null });
      return;
    }

    // 指定ターミナルで Claude が最近表示したコードブロック(コマンド)一覧。
    // 端末画面は折返し・字下げ入りで原文を復元できないため、セッション記録から原文を返す
    // (詳細は lib/codeblocks.js)。UI = term.js の >_ ボタン。
    if (p === '/api/term/codeblocks' && req.method === 'GET') {
      try {
        sendJson(res, 200, { blocks: await getCodeBlocks(url.searchParams.get('sid')) });
      } catch (e) {
        sendJson(res, 500, { error: e.message });
      }
      return;
    }

    if (p === '/api/term/add' && req.method === 'POST') {
      const body = await readBody(req);
      const term = addTerminal(body.title);
      // EZbrowserからの追加: dir指定があればその場所でtmuxセッションを事前生成(CLI/Claude)
      if (body.dir) {
        try {
          const dir = await safePath(body.dir); // $HOME 配下のみ
          await createSession(term.sid, dir, body.kind === 'claude' ? 'claude' : 'cli');
        } catch { /* 事前生成失敗でもレジストリは作成済み。WS接続時に既定生成される */ }
      }
      sendJson(res, 200, { terminal: term });
      return;
    }

    if (p === '/api/term/remove' && req.method === 'POST') {
      const body = await readBody(req);
      await removeTerminal(body.sid);
      sendJson(res, 200, { ok: true });
      return;
    }

    if (p === '/api/term/send' && req.method === 'POST') {
      const body = await readBody(req);
      try {
        await sendKey(body.sid, body.key);
        sendJson(res, 200, { ok: true });
      } catch (e) {
        sendJson(res, 400, { error: e.message });
      }
      return;
    }

    // ファイルアップロード: 生バイトを受け取り、指定端末のカレントディレクトリ直下に保存する。
    // クエリ ?sid=<端末sid>&name=<元ファイル名>。保存後の絶対パスを返す。
    if (p === '/api/upload' && req.method === 'POST') {
      // R-120 (2026-11-11): 本文を丸ごとメモリに持たず(以前は最大 100MB をヒープに積んで OOM の恐れ)、
      // サイズを数えながら保存先の一時ファイルへ直接流し、終わったら改名する。同時実行は UPLOAD_MAX_CONCURRENT まで。
      if (uploadsInFlight >= UPLOAD_MAX_CONCURRENT) {
        req.resume();
        sendJson(res, 429, { error: L(req, 'アップロードが混み合っています。少し待ってください', 'Too many concurrent uploads. Please wait.') });
        return;
      }
      uploadsInFlight += 1;
      try {
        // 保存先: ?dir= 指定があれば(EZbrowserの現在フォルダ) realpath検証してそこへ、
        // なければ端末のCWD配下の docs/ フォルダ。CWD が取れない・ホームの外なら $HOME/docs へ。
        let dir;
        const dirParam = url.searchParams.get('dir');
        try {
          if (dirParam) {
            dir = await safePath(dirParam); // $HOME 配下のみ許可
          } else {
            const baseDir = (await getCwd(url.searchParams.get('sid'))) || REAL_ROOT;
            try { dir = await safePath(path.join(baseDir, 'docs'), { mustExist: false }); }
            catch { dir = path.join(REAL_ROOT, 'docs'); }   // R-120: ホームの外には書かない
          }
        } catch (e) {
          req.resume();
          sendJson(res, e.status || 500, { error: e.message });
          return;
        }

        // ファイル名の安全化: basename → 制御文字/スラッシュ/空白を除去し、衝突回避の時刻接頭辞を付与
        const raw = path.basename(String(url.searchParams.get('name') || 'file'));
        let clean = raw.replace(/[\x00-\x1f/\\]/g, '').replace(/\s+/g, '_').replace(/^\.+/, '');
        if (!clean) clean = 'file';
        const stamp = new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14); // YYYYMMDDhhmmss
        const safeName = `${stamp}_${clean}`;

        // パストラバーサル防止: 解決後のパスが dir 配下に収まることを検証
        const dest = path.resolve(dir, safeName);
        if (dest !== path.join(path.resolve(dir), safeName)) {
          req.resume();
          sendJson(res, 400, { error: '不正なファイル名です' });
          return;
        }
        const tmp = `${dest}.part`;
        let size = 0;
        const counter = new Transform({
          transform(chunk, _enc, cb) {
            size += chunk.length;
            if (size > UPLOAD_MAX_BYTES) cb(Object.assign(new Error('too large'), { status: 413 }));
            else cb(null, chunk);
          },
        });
        try {
          await fs.promises.mkdir(dir, { recursive: true }); // docs/ が無ければ作成
          await pipeline(req, counter, fs.createWriteStream(tmp, { flags: 'wx' }));
          if (size === 0) throw Object.assign(new Error('ファイルが空です'), { status: 400 });
          await fs.promises.rename(tmp, dest);
          audit(req, 'upload', { path: dest, size });
          sendJson(res, 200, { path: dest, name: safeName });
        } catch (e) {
          await fs.promises.rm(tmp, { force: true }).catch(() => {});
          if (e.status === 413) sendJson(res, 413, { error: `ファイルが大きすぎます (上限${UPLOAD_MAX_BYTES / 1024 / 1024}MB)` });
          else if (e.status === 400) sendJson(res, 400, { error: e.message });
          else sendJson(res, 500, { error: `保存に失敗しました: ${e.message}` });
        }
      } finally {
        uploadsInFlight -= 1;
      }
      return;
    }

    // ===== EZbrowser: ファイルシステム API (すべて $HOME 配下のみ, 認証必須) =====
    if (p === '/api/fs/list' && req.method === 'GET') {
      try {
        const dir = await safePath(url.searchParams.get('path') || REAL_ROOT);
        const st = await fs.promises.stat(dir);
        if (!st.isDirectory()) throw new HttpError(400, 'フォルダではありません');
        const showHidden = url.searchParams.get('hidden') === '1';
        let names = await fs.promises.readdir(dir);
        if (!showHidden) names = names.filter((n) => !n.startsWith('.'));
        const entries = [];
        for (const n of names) {
          try { entries.push(await statEntry(dir, n)); } catch { /* 壊れたsymlink等は無視 */ }
        }
        entries.sort((a, b) => (a.type === b.type ? a.name.localeCompare(b.name) : a.type === 'dir' ? -1 : 1));
        sendJson(res, 200, { path: dir, parent: dir === REAL_ROOT ? null : path.dirname(dir), root: REAL_ROOT, entries });
      } catch (e) { sendJson(res, e.status || 500, { error: e.message }); }
      return;
    }

    if (p === '/api/fs/read' && req.method === 'GET') {
      try {
        const file = await safePath(url.searchParams.get('path'));
        const st = await fs.promises.stat(file);
        if (!st.isFile()) throw new HttpError(400, 'ファイルではありません');
        if (st.size > 2 * 1024 * 1024) throw new HttpError(413, 'ファイルが大きすぎます (2MB上限)');
        const buf = await fs.promises.readFile(file);
        if (!isTextFile(buf)) { sendJson(res, 415, { error: 'binary' }); return; }
        sendJson(res, 200, { path: file, name: path.basename(file), content: buf.toString('utf8'), mode: st.mode & 0o777 });
      } catch (e) { sendJson(res, e.status || 500, { error: e.message }); }
      return;
    }

    if (p === '/api/fs/write' && req.method === 'POST') {
      const body = await readBody(req, 4 * 1024 * 1024);
      try {
        const file = await safePath(body.path);
        const st = await fs.promises.stat(file);
        if (!st.isFile()) throw new HttpError(400, 'ファイルではありません');
        const tmp = file + '.eztmp';
        await fs.promises.writeFile(tmp, String(body.content ?? ''), 'utf8');
        await fs.promises.chmod(tmp, st.mode & 0o7777);   // R-089: 元の権限を引き継ぐ(600の秘密ファイルを644に戻さない)
        await fs.promises.rename(tmp, file);
        const s2 = await fs.promises.stat(file);
        sendJson(res, 200, { ok: true, mtime: s2.mtimeMs });
      } catch (e) { sendJson(res, e.status || 500, { error: e.message }); }
      return;
    }

    if (p === '/api/fs/create' && req.method === 'POST') {
      const body = await readBody(req, 4 * 1024 * 1024);
      try {
        const dir = await safePath(body.dir);
        const dest = await uniqueChild(dir, (body.name && String(body.name)) || 'new.txt');
        await fs.promises.writeFile(dest, String(body.content ?? ''), { flag: 'wx' });
        sendJson(res, 200, { ok: true, path: dest, name: path.basename(dest) });
      } catch (e) { sendJson(res, e.status || 500, { error: e.message }); }
      return;
    }

    if (p === '/api/fs/mkdir' && req.method === 'POST') {
      const body = await readBody(req);
      try {
        const dir = await safePath(body.dir);
        const dest = await uniqueChild(dir, 'new');
        await fs.promises.mkdir(dest);
        sendJson(res, 200, { ok: true, path: dest, name: path.basename(dest) });
      } catch (e) { sendJson(res, e.status || 500, { error: e.message }); }
      return;
    }

    if (p === '/api/fs/rename' && req.method === 'POST') {
      const body = await readBody(req);
      try {
        const dir = await safePath(body.dir);
        const src = await childPathNoFollow(dir, body.name);   // R-090: リンク自体を改名(リンク先を動かさない)
        const dst = await childPath(dir, body.newName, { mustExist: false });
        await fs.promises.rename(src, dst);
        if (body.mode != null) {
          const m = Number(body.mode);
          if (!Number.isInteger(m) || m < 0 || m > 0o777) throw new HttpError(400, '権限指定が不正です');
          const ls = await fs.promises.lstat(dst);
          if (!ls.isSymbolicLink()) await fs.promises.chmod(dst, m);   // R-090: リンク先の権限を変えない
        }
        audit(req, 'fs_rename', { from: src, to: dst, mode: body.mode ?? null });
        sendJson(res, 200, { ok: true, name: path.basename(dst) });
      } catch (e) { sendJson(res, e.status || 500, { error: e.message }); }
      return;
    }

    if (p === '/api/fs/chmod' && req.method === 'POST') {
      const body = await readBody(req);
      try {
        const dir = await safePath(body.dir);
        const target = await childPathNoFollow(dir, body.name);   // R-090
        const m = Number(body.mode);
        if (!Number.isInteger(m) || m < 0 || m > 0o777) throw new HttpError(400, '権限指定が不正です');
        if ((await fs.promises.lstat(target)).isSymbolicLink()) throw new HttpError(400, 'シンボリックリンクの権限は変更できません');
        await fs.promises.chmod(target, m);
        audit(req, 'fs_chmod', { target, mode: m.toString(8) });
        sendJson(res, 200, { ok: true, mode: m });
      } catch (e) { sendJson(res, e.status || 500, { error: e.message }); }
      return;
    }

    if (p === '/api/fs/delete' && req.method === 'POST') {
      const body = await readBody(req);
      try {
        const dir = await safePath(body.dir);
        const names = Array.isArray(body.names) ? body.names : [];
        if (!names.length) throw new HttpError(400, '対象がありません');
        let n = 0;
        for (const name of names) {
          const target = await childPathNoFollow(dir, name);   // R-090: リンクはリンク自体を消す(中身を消さない)
          if (target === REAL_ROOT) throw new HttpError(400, 'ルートは削除できません');
          await fs.promises.rm(target, { recursive: true, force: true });
          n += 1;
        }
        audit(req, 'fs_delete', { dir, names: names.slice(0, 20), n });
        sendJson(res, 200, { ok: true, deleted: n });
      } catch (e) { sendJson(res, e.status || 500, { error: e.message }); }
      return;
    }

    if (p === '/api/fs/download' && req.method === 'GET') {
      try {
        const dir = await safePath(url.searchParams.get('dir'));
        const target = await childPath(dir, url.searchParams.get('name') || '');
        const st = await fs.promises.stat(target);
        if (!st.isFile()) throw new HttpError(400, 'フォルダはアーカイブでDLしてください');
        res.writeHead(200, {
          'Content-Type': 'application/octet-stream',
          'Content-Disposition': `attachment; filename*=UTF-8''${encodeURIComponent(path.basename(target))}`,
          'Content-Length': st.size,
        });
        fs.createReadStream(target).pipe(res);
      } catch (e) { sendJson(res, e.status || 500, { error: e.message }); }
      return;
    }

    // インライン表示用: 画像/PDF を inline で(正しい Content-Type で)返す。
    // PDF は新規タブで開き #page=N で指定ページへ飛べる(AIP項番リンク用)。内蔵PDFビューアは
    // ページ移動時に Range で部分取得するため 206 対応が必須(未対応だと先頭ページで止まる)。
    // heap(128MB上限)を圧迫しないよう必ずストリーム配信する。
    if (p === '/api/fs/raw' && req.method === 'GET') {
      try {
        const dir = await safePath(url.searchParams.get('dir'));
        const target = await childPath(dir, url.searchParams.get('name') || '');
        const st = await fs.promises.stat(target);
        if (!st.isFile()) throw new HttpError(400, 'ファイルではありません');
        const INLINE_TYPES = {
          '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.gif': 'image/gif',
          '.webp': 'image/webp', '.svg': 'image/svg+xml', '.bmp': 'image/bmp', '.ico': 'image/x-icon',
          '.pdf': 'application/pdf',
          '.html': 'text/html; charset=utf-8', '.htm': 'text/html; charset=utf-8',
        };
        const ext = path.extname(target).toLowerCase();
        const type = INLINE_TYPES[ext];
        if (!type) throw new HttpError(415, 'インライン表示できない種類です');
        const maxSize = ext === '.pdf' ? 120 * 1024 * 1024 : 20 * 1024 * 1024;
        if (st.size > maxSize) throw new HttpError(413, 'ファイルが大きすぎます');
        const headers = {
          'Content-Type': type,
          'Accept-Ranges': 'bytes', // Rangeに対応している旨をビューアへ通知
          'Cache-Control': 'private, max-age=60',
          'X-Content-Type-Options': 'nosniff',
        };
        if (ext === '.pdf') headers['Content-Disposition'] = 'inline'; // DLさせず内蔵ビューアで開く
        // R-005: HTML/SVG は固有の不透明オリジンに隔離して返す(allow-same-origin を付けない)。
        // 外部由来の HTML/SVG 内のスクリプトが、ログイン中の EZOS の権限(Cookie/API)で動くのを防ぐ。
        if (ext === '.html' || ext === '.htm' || ext === '.svg') {
          headers['Content-Security-Policy'] = 'sandbox allow-scripts allow-popups';
        }

        // Range 要求は 206 Partial Content で応答("bytes=start-end" / 末尾指定 "bytes=-N")。
        const m = /^bytes=(\d*)-(\d*)$/.exec((req.headers.range || '').trim());
        if (m && (m[1] || m[2])) {
          let start = m[1] ? parseInt(m[1], 10) : 0;
          let end = m[2] ? parseInt(m[2], 10) : st.size - 1;
          if (!m[1]) { start = Math.max(0, st.size - parseInt(m[2], 10)); end = st.size - 1; } // 末尾Nバイト
          end = Math.min(end, st.size - 1);
          if (Number.isNaN(start) || Number.isNaN(end) || start > end || start >= st.size) {
            res.writeHead(416, { 'Content-Range': `bytes */${st.size}` }).end();
            return;
          }
          res.writeHead(206, { ...headers, 'Content-Range': `bytes ${start}-${end}/${st.size}`, 'Content-Length': end - start + 1 });
          fs.createReadStream(target, { start, end }).pipe(res);
          return;
        }

        res.writeHead(200, { ...headers, 'Content-Length': st.size });
        fs.createReadStream(target).pipe(res);
      } catch (e) { sendJson(res, e.status || 500, { error: e.message }); }
      return;
    }

    if (p === '/api/fs/archive' && req.method === 'POST') {
      const body = await readBody(req);
      try {
        const dir = await safePath(body.dir);
        const names = (Array.isArray(body.names) ? body.names : []).map((n) => path.basename(String(n)));
        if (!names.length) throw new HttpError(400, '対象がありません');
        for (const name of names) await childPath(dir, name); // 各存在＋basename検証
        const stamp = new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14);
        const fn = names.length === 1 ? `${names[0]}.tar.gz` : `ezbrowser_${stamp}.tar.gz`;
        res.writeHead(200, {
          'Content-Type': 'application/gzip',
          'Content-Disposition': `attachment; filename*=UTF-8''${encodeURIComponent(fn)}`,
        });
        // シェル非経由(spawn+配列) + -C で親へ移動 + -- でオプション終端 + basenameのみ = 引数注入なし
        const child = spawn('tar', ['-czf', '-', '-C', dir, '--', ...names], { stdio: ['ignore', 'pipe', 'ignore'] });
        child.stdout.pipe(res);
        req.on('close', () => child.kill('SIGKILL'));
        child.on('error', () => { if (!res.headersSent) sendJson(res, 500, { error: 'アーカイブ作成に失敗' }); else res.end(); });
      } catch (e) { sendJson(res, e.status || 500, { error: e.message }); }
      return;
    }

    if (p === '/api/conversations' && req.method === 'GET') {
      const list = getConversations()
        .map(({ id, title, updatedAt, messages }) => ({
          id, title, updatedAt, count: messages.length,
        }))
        .sort((a, b) => b.updatedAt - a.updatedAt);
      sendJson(res, 200, { conversations: list });
      return;
    }

    if (p === '/api/conversation' && req.method === 'GET') {
      const conv = getConversations().find((c) => c.id === url.searchParams.get('id'));
      if (!conv) {
        sendJson(res, 404, { error: 'not found' });
        return;
      }
      sendJson(res, 200, { conversation: conv });
      return;
    }

    if (p === '/api/conversation-delete' && req.method === 'POST') {
      const body = await readBody(req);
      saveConversations(getConversations().filter((c) => c.id !== body.id));
      sendJson(res, 200, { ok: true });
      return;
    }

    if (p === '/api/stop' && req.method === 'POST') {
      const body = await readBody(req);
      running.get(body.convId)?.kill();
      sendJson(res, 200, { ok: true });
      return;
    }

    if (p === '/api/chat' && req.method === 'POST') {
      const body = await readBody(req, 4 * 1024 * 1024);
      const prompt = String(body.prompt || '').trim();
      if (!prompt) {
        sendJson(res, 400, { error: 'プロンプトが空です' });
        return;
      }

      const convs = getConversations();
      let conv = body.convId ? convs.find((c) => c.id === body.convId) : null;
      if (!conv) {
        conv = {
          id: randomUUID(),
          title: prompt.slice(0, 40),
          claudeSessionId: null,
          createdAt: Date.now(),
          updatedAt: Date.now(),
          messages: [],
        };
        convs.push(conv);
      }
      if (running.has(conv.id)) {
        sendJson(res, 409, { error: 'この会話は実行中です' });
        return;
      }

      // SSE開始
      res.writeHead(200, {
        'Content-Type': 'text/event-stream; charset=utf-8',
        'Cache-Control': 'no-store',
        'X-Accel-Buffering': 'no',
        'Connection': 'keep-alive',
      });
      const send = (ev, data) => {
        res.write(`event: ${ev}\ndata: ${JSON.stringify(data)}\n\n`);
      };
      send('meta', { convId: conv.id, title: conv.title });

      const heartbeat = setInterval(() => res.write(': ping\n\n'), 15000);

      let assistantText = '';
      const proc = runClaude({
        prompt,
        resumeSessionId: conv.claudeSessionId,
        allowTools: !!body.tools,
        onEvent: (ev) => {
          switch (ev.type) {
            case 'init':
              send('init', { model: ev.model });
              break;
            case 'delta':
              assistantText += ev.text;
              send('delta', { text: ev.text });
              break;
            case 'thinking':
              send('thinking', { text: ev.text });
              break;
            case 'tool':
              send('tool', { name: ev.name });
              break;
            case 'result': {
              if (ev.sessionId) conv.claudeSessionId = ev.sessionId;
              const finalText = assistantText || ev.text;
              conv.messages.push({ role: 'user', text: prompt, ts: Date.now() });
              conv.messages.push({ role: 'assistant', text: finalText, ts: Date.now() });
              conv.updatedAt = Date.now();
              saveConversations(convs);
              send('done', {
                convId: conv.id,
                isError: ev.isError,
                errorText: ev.isError && !assistantText ? ev.text : undefined,
                durationMs: ev.durationMs,
                costUsd: ev.costUsd,
              });
              break;
            }
            case 'error':
              send('error', { message: ev.message });
              break;
          }
        },
      });

      running.set(conv.id, proc);
      req.on('close', () => proc.kill());
      await proc.done;
      running.delete(conv.id);
      clearInterval(heartbeat);
      res.end();
      return;
    }

    sendJson(res, 404, { error: 'unknown endpoint' });
  } catch (e) {
    console.error(e);
    if (!res.headersSent) {
      sendJson(res, 500, { error: 'server error' });
    } else {
      res.end();
    }
  }
});

/* ---------------- ページレンダリング ---------------- */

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
    ? '<script src="/vendor/xterm.js"></script><script src="/vendor/addon-fit.js"></script><script src="/vendor/addon-clipboard.js"></script><script src="/vendor/addon-web-links.js"></script><script src="/assets/term.js"></script><script src="/assets/ezhl.js"></script><script src="/assets/ezeditor.js"></script><script src="/assets/ezbrowser.js"></script><script src="/assets/menu.js"></script>'
    : '<script src="/assets/app.js"></script>'}
</body>
</html>`;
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
