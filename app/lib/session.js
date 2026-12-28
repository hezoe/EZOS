// ログイン状態: challenge(短命・メモリ)、ログイン前 API の回数制限、セッショントークンと Cookie。
// 認証トークンの期限・ハッシュ等の純粋ロジックは ./authtokens.js(単体テスト可)。
import { randomUUID } from 'node:crypto';
import { readJson, writeJson } from './store.js';
import { AUTH_TTL_MS, REAUTH_WINDOW_MS, hashToken, pruneTokens, newToken, resolveSession } from './authtokens.js';
import { clientIp } from './http.js';

/* ---- challenge ---- */
const challenges = new Map(); // id -> { challenge, purpose, expires }
const CHALLENGE_MAX = 500;   // R-052: ログイン前に無制限に積まれないよう上限(超えたら最古を捨てる)

export function newChallengeId(challenge, purpose) {
  const id = randomUUID();
  for (const [k, v] of challenges) {
    if (v.expires < Date.now()) challenges.delete(k);
  }
  while (challenges.size >= CHALLENGE_MAX) challenges.delete(challenges.keys().next().value);
  challenges.set(id, { challenge, purpose, expires: Date.now() + 5 * 60 * 1000 });
  return id;
}

export function takeChallenge(id, purpose) {
  const c = challenges.get(id);
  challenges.delete(id);
  if (!c || c.purpose !== purpose || c.expires < Date.now()) return null;
  return c.challenge;
}

/* ---- R-052: ログイン前 API(options/verify)の送信元ごとの回数制限(1 分 20 回) ---- */
const preAuthHits = new Map();   // ip -> [ms...]
export function preAuthRateOk(req, max = 20, windowMs = 60_000) {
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

/* ---- セッショントークン(auth_tokens.json。保存されるのはハッシュだけ) ---- */
const TOKENS_FILE = 'auth_tokens.json';
const getAuthTokens = () => readJson(TOKENS_FILE, {});

export function issueAuthToken() {
  const tokens = pruneTokens(getAuthTokens());
  const now = Date.now();
  const token = newToken();
  tokens[hashToken(token)] = { abs: now + AUTH_TTL_MS, seen: now };
  writeJson(TOKENS_FILE, tokens);
  return token;   // 生トークンを Cookie に入れる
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
  if (s.migrated) writeJson(TOKENS_FILE, tokens);
  return { key: s.key, rec: s.rec, tokens };
}

export function isAuthed(req) {
  const s = sessionFromReq(req);
  if (!s) return false;
  const now = Date.now();
  // 無操作失効の基準(seen)を滑らせる。書き込み過多を避けるため1時間ごとに間引く。
  if (!s.rec.seen || now - s.rec.seen > 3600 * 1000) {
    s.rec.seen = now;
    writeJson(TOKENS_FILE, s.tokens);
  }
  return true;
}

// R-026: いま再認証済みか(パスキーの追加・削除の直前に通す)。
export function reauthFresh(req) {
  const s = sessionFromReq(req);
  return !!(s && s.rec.reauthAt && Date.now() - s.rec.reauthAt < REAUTH_WINDOW_MS);
}

// R-025: このセッションだけサーバー側でも失効させる(漏れた Cookie を無効化)。
export function endSession(req) {
  const s = sessionFromReq(req);
  if (s) { delete s.tokens[s.key]; writeJson(TOKENS_FILE, s.tokens); }
}
// R-025: すべての端末からログアウト(全トークンを失効)。
export function endAllSessions() {
  writeJson(TOKENS_FILE, {});
}
// 現在のセッションに再認証時刻を記録(REAUTH_WINDOW_MS だけパスキー操作を許可)。
export function markReauthed(req) {
  const s = sessionFromReq(req);
  if (s) { s.rec.reauthAt = Date.now(); writeJson(TOKENS_FILE, s.tokens); }
}
// R-025: 現在のセッション以外を全部失効させる(奪われたセッションでの居座りを断ち切る)。
export function endOtherSessions(req) {
  const s = sessionFromReq(req);
  if (s) writeJson(TOKENS_FILE, { [s.key]: s.rec });
}

/* ---- セッション Cookie(属性を書く場所はここだけ) ---- */
const sessionCookie = (name, value, maxAgeSec) =>
  `${name}=${value}; Path=/; Max-Age=${maxAgeSec}; HttpOnly; Secure; SameSite=Lax`;
export function setSessionCookie(res, token) {
  res.setHeader('Set-Cookie', sessionCookie('__Host-ezsess', token, AUTH_TTL_MS / 1000));
}
export function clearSessionCookies(res) {
  res.setHeader('Set-Cookie', [sessionCookie('__Host-ezsess', '', 0), sessionCookie('ezsess', '', 0)]);
}
