// R-026: 認証イベントを ntfy で知らせる(best-effort。watchdog と同じ設定を使い、無ければ沈黙)。
// EZOS 追加策 B (2026-11-13): 通知に「どこから・どの端末・どのパスキーで」を入れ、初めての端末からの
// ログインと、認証の失敗の連続を高優先で知らせる(乗っ取りに分単位で気づくため)。
import fs from 'node:fs';
import { readJson, writeJson } from './store.js';
import { clientIp } from './http.js';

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

export function notifyAuth(message, priority = 'default', tags = 'key') {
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

function deviceSummary(req) {
  const ua = String(req.headers['user-agent'] || '');
  const os = /Windows/.test(ua) ? 'Windows' : /iPhone|iPad/.test(ua) ? 'iOS' : /Android/.test(ua) ? 'Android'
    : /Mac OS X/.test(ua) ? 'macOS' : /CrOS/.test(ua) ? 'ChromeOS' : /Linux/.test(ua) ? 'Linux' : '不明OS';
  const br = /Edg\//.test(ua) ? 'Edge' : /OPR\//.test(ua) ? 'Opera' : /Chrome\//.test(ua) ? 'Chrome'
    : /Firefox\//.test(ua) ? 'Firefox' : /Safari\//.test(ua) ? 'Safari' : '不明ブラウザ';
  return `${os} / ${br}`;
}

export function authContextLines(req, extra = {}) {
  const lines = [`IP: ${clientIp(req)}`, `端末: ${deviceSummary(req)}`];
  if (extra.passkey) lines.push(`パスキー: ${extra.passkey}`);
  lines.push(new Date().toLocaleString('ja-JP', { timeZone: 'Asia/Tokyo' }));
  return lines.join('\n');
}

// 端末(OS/ブラウザ)×パスキーの組を覚え、初めての組からのログインを見分ける
export function rememberDevice(req, passkeyId) {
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
export function noteAuthFailure(req, kind) {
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
