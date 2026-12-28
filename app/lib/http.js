// HTTP の共通ヘルパー: JSON 応答・本文の読み取り・送信元 IP・監査の記録・表示言語。
import net from 'node:net';

export function sendJson(res, code, data) {
  const body = JSON.stringify(data);
  res.writeHead(code, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
  });
  res.end(body);
}

export async function readBody(req, limit = 1024 * 1024) {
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

// R-052/R-117: 送信元 IP。EZOS は Caddy(docker の私設網)から届くので、その時だけ X-Real-IP /
// X-Forwarded-For(先頭)を IP として正しい値に限り信用する。それ以外は TCP の接続元。
export function clientIp(req) {
  const remote = String(req.socket?.remoteAddress || '').replace(/^::ffff:/, '');
  const viaProxy = remote === '127.0.0.1' || remote === '::1' || /^172\.(1[6-9]|2\d|3[01])\./.test(remote);
  const cand = viaProxy
    ? (String(req.headers['x-real-ip'] || '').trim() || String(req.headers['x-forwarded-for'] || '').split(',')[0].trim())
    : '';
  return cand && net.isIP(cand) ? cand : remote;
}

// R-117: 監査の記録(1 行 JSON を journald へ)。ログイン・パスキー・ファイル操作・更新の適用。
export function audit(req, event, extra = {}) {
  try {
    console.log(JSON.stringify({ t: new Date().toISOString(), audit: event, ip: clientIp(req), ...extra }));
  } catch { /* 記録の失敗で処理は止めない */ }
}

export function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

// 表示言語 ('ja' | 'en' | 'he')。ezlang cookie(設定ビュー/メニューで保存)由来、既定は ja
export function langMode(req) {
  const m = /(?:^|;\s*)ezlang=(ja|en|he)/.exec(req.headers.cookie || '');
  return m ? m[1] : 'ja';
}
// ヘブライ語など右横書き(RTL)言語かどうか
export function isRTL(lang) { return lang === 'he'; }
// リクエスト言語に応じてサーバー側メッセージ(主に認証フローのエラー)を出し分ける。
// he(ヘブライ語)を含む非日本語は英語にフォールバックする。
export function L(req, ja, en) { return langMode(req) === 'ja' ? ja : en; }
