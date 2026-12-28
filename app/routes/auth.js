// パスキー認証の経路: 登録・ログイン・再認証・ログアウト・パスキーの一覧と削除。
import {
  generateRegistrationOptions,
  verifyRegistrationResponse,
  generateAuthenticationOptions,
  verifyAuthenticationResponse,
} from '@simplewebauthn/server';
import { readJson, writeJson, removeJson } from '../lib/store.js';
import { sendJson, readBody, audit, L } from '../lib/http.js';
import {
  newChallengeId, takeChallenge, isAuthed, reauthFresh, issueAuthToken, setSessionCookie, clearSessionCookies,
  endSession, endAllSessions, markReauthed, endOtherSessions,
} from '../lib/session.js';
import { notifyAuth, authContextLines, rememberDevice, noteAuthFailure } from '../lib/authnotify.js';

const getCredentials = () => readJson('credentials.json', []);

// R-026: パスキーの追加・削除は直前の再認証が要る
function needReauth(req, res) {
  sendJson(res, 401, { error: L(req, '再認証が必要です', 'Re-authentication required.'), reauth: true });
}

function badChallenge(req, res) {
  sendJson(res, 400, { error: L(req, 'チャレンジが無効です。やり直してください', 'Challenge is invalid. Please try again.') });
}

/* ---- ログイン(purpose='auth')と再認証(purpose='reauth')は、options と verify が purpose 違いだけ ---- */

async function assertionOptions({ req, res, cfg }, purpose) {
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
  const challengeId = newChallengeId(options.challenge, purpose);
  sendJson(res, 200, { options, challengeId });
}

const ASSERTION_FAIL = {
  auth: { log: 'login', event: 'login_fail', kind: 'ログイン', ja: 'ログインに失敗しました。やり直してください', en: 'Login failed. Please try again.' },
  reauth: { log: 're-auth', event: 'reauth_fail', kind: '再認証', ja: '再認証に失敗しました。やり直してください', en: 'Re-authentication failed. Please try again.' },
};

// 署名を検証し、通れば該当のパスキー(counter を更新して保存済み)を返す。失敗なら応答を出して null。
async function verifyAssertion({ req, res, cfg, body }, purpose) {
  const fail = ASSERTION_FAIL[purpose];
  const challenge = takeChallenge(body.challengeId, purpose);
  if (!challenge) { badChallenge(req, res); return null; }
  const creds = getCredentials();
  const cred = creds.find((c) => c.id === body.authResp?.id);
  if (!cred) {
    sendJson(res, 403, { error: L(req, '未知のパスキーです', 'Unknown passkey.') });
    return null;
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
    console.error(`[auth] ${fail.log} failed:`, e.message);
    audit(req, fail.event);
    noteAuthFailure(req, fail.kind);
    sendJson(res, 403, { error: L(req, fail.ja, fail.en) });
    return null;
  }
  if (!verification.verified) {
    sendJson(res, 403, { error: L(req, '検証に失敗しました', 'Verification failed.') });
    return null;
  }
  cred.counter = verification.authenticationInfo.newCounter;
  writeJson('credentials.json', creds);
  return cred;
}

/* ---- パスキーの登録 ---- */

async function regOptions(ctx) {
  const { req, res, cfg, body } = ctx;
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
    needReauth(req, res);   // R-026: ログイン済みユーザーがパスキーを追加するときは直前の再認証を要求する。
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
}

async function regVerify({ req, res, cfg, body }) {
  // R-026: ログイン済みでの追加は再認証を要求(未認証=登録ウィンドウ経由はウィンドウが認可)。
  const authed = isAuthed(req);
  if (authed && !reauthFresh(req)) { needReauth(req, res); return; }
  const challenge = takeChallenge(body.challengeId, 'reg');
  if (!challenge) { badChallenge(req, res); return; }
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
  if (!authed) removeJson('reg-window.json');
  audit(req, 'passkey_register', { passkey: credential.id.slice(0, 8), viaWindow: !authed });
  rememberDevice(req, credential.id);
  notifyAuth(`🔑 EZOS: パスキーを登録しました${authed ? '' : '(登録ウィンドウ経由)'}\n${authContextLines(req, { passkey: creds[creds.length - 1].label })}`, 'high');
  setSessionCookie(res, issueAuthToken());
  sendJson(res, 200, { ok: true });
}

/* ---- ログイン ---- */

async function loginVerify(ctx) {
  const { req, res } = ctx;
  const cred = await verifyAssertion(ctx, 'auth');
  if (!cred) return;
  audit(req, 'login_ok', { passkey: cred.id.slice(0, 8) });
  const first = rememberDevice(req, cred.id);
  notifyAuth(`${first ? '🆕 ' : ''}EZOS にログインしました${first ? '(初めての端末)' : ''}\n${authContextLines(req, { passkey: cred.label || cred.id.slice(0, 8) })}`,
    first ? 'high' : 'default');
  setSessionCookie(res, issueAuthToken());
  sendJson(res, 200, { ok: true });
}

async function reauthVerify(ctx) {
  const { req, res } = ctx;
  const cred = await verifyAssertion(ctx, 'reauth');
  if (!cred) return;
  markReauthed(req);
  audit(req, 'reauth_ok');
  sendJson(res, 200, { ok: true });
}

/* ---- ログアウト・パスキーの管理 ---- */

function logout({ req, res }) {
  endSession(req);
  audit(req, 'logout');
  clearSessionCookies(res);
  sendJson(res, 200, { ok: true });
}

function logoutAll({ req, res }) {
  endAllSessions();
  audit(req, 'logout_all');
  clearSessionCookies(res);
  sendJson(res, 200, { ok: true });
}

// 登録済みパスキーの一覧(設定ビューのパスキー端末管理)。機微な公開鍵等は返さない。
function listPasskeys({ res }) {
  const list = getCredentials().map((c) => ({
    id: c.id, label: c.label || 'passkey', createdAt: c.createdAt || null,
  }));
  sendJson(res, 200, { passkeys: list });
}

// パスキー削除。締め出し防止のため最後の1件は削除させない。
async function deletePasskey({ req, res }) {
  // R-026: 削除の前に再認証(直近 REAUTH_WINDOW_MS 以内)を要求。
  if (!reauthFresh(req)) { needReauth(req, res); return; }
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
  endOtherSessions(req);   // R-025: パスキーを削除したら、現在のセッション以外を全部失効させる
  audit(req, 'passkey_delete', { passkey: String(body.id).slice(0, 8) });
  notifyAuth(`🗑 EZOS: パスキーを削除しました\n${authContextLines(req, { passkey: String(body.id).slice(0, 8) })}`, 'high');
  sendJson(res, 200, { ok: true });
}

export const routes = [
  // ログイン前(Origin 代わりの X-Requested-With 検査の後・認証の前)
  { method: 'POST', path: '/api/reg-options', gate: 'preauth', rateLimit: true, body: true, handler: regOptions },
  { method: 'POST', path: '/api/reg-verify', gate: 'preauth', rateLimit: true, body: true, handler: regVerify },
  { method: 'POST', path: '/api/login-options', gate: 'preauth', rateLimit: true, handler: (ctx) => assertionOptions(ctx, 'auth') },
  { method: 'POST', path: '/api/login-verify', gate: 'preauth', rateLimit: true, body: true, handler: loginVerify },
  // ログイン必須
  { method: 'POST', path: '/api/logout', gate: 'authed', handler: logout },
  { method: 'POST', path: '/api/logout-all', gate: 'authed', handler: logoutAll },
  // R-026: パスキーの追加・削除の前に再認証する(セッションを奪われても勝手に鍵を足せない)。
  { method: 'POST', path: '/api/reauth-options', gate: 'authed', rateLimit: true, handler: (ctx) => assertionOptions(ctx, 'reauth') },
  { method: 'POST', path: '/api/reauth-verify', gate: 'authed', rateLimit: true, body: true, handler: reauthVerify },
  { method: 'GET', path: '/api/passkeys', gate: 'authed', handler: listPasskeys },
  { method: 'POST', path: '/api/passkeys/delete', gate: 'authed', handler: deletePasskey },
];
