// ターミナルのタブ一覧(全ブラウザ共有)と、端末への操作の経路。
import { sendJson } from '../lib/http.js';
import { getStates, sendKey, getTitles, getCwd, createSession } from '../lib/termstate.js';
import { getCodeBlocks } from '../lib/codeblocks.js';
import { listTerminals, addTerminal, removeTerminal } from '../lib/terminals.js';
import { safePath } from '../lib/filemgr.js';

// タブ構成 + 各ターミナルの状態をまとめて返す (全デバイスで同一)
// タイトルは各ターミナルの現在ディレクトリ名 (cdに追従)。
// 同じディレクトリが複数あるときは workspace1, workspace2 と枝番を付ける
async function termView({ res }) {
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
}

// 指定ターミナルの現在ディレクトリ(相対パスのファイルクリックをEZeditorで開く際の基準)
async function termCwd({ res, url }) {
  const cwd = await getCwd(url.searchParams.get('sid'));
  sendJson(res, 200, { cwd: cwd || null });
}

// 指定ターミナルで Claude が最近表示したコードブロック(コマンド)一覧。
// 端末画面は折返し・字下げ入りで原文を復元できないため、セッション記録から原文を返す
// (詳細は lib/codeblocks.js)。UI = term.js の >_ ボタン。
async function termCodeblocks({ res, url }) {
  try {
    sendJson(res, 200, { blocks: await getCodeBlocks(url.searchParams.get('sid')) });
  } catch (e) {
    sendJson(res, 500, { error: e.message });
  }
}

async function termAdd({ res, body }) {
  const term = addTerminal(body.title);
  // EZbrowserからの追加: dir指定があればその場所でtmuxセッションを事前生成(CLI/Claude)
  if (body.dir) {
    try {
      const dir = await safePath(body.dir); // $HOME 配下のみ
      await createSession(term.sid, dir, body.kind === 'claude' ? 'claude' : 'cli');
    } catch { /* 事前生成失敗でもレジストリは作成済み。WS接続時に既定生成される */ }
  }
  sendJson(res, 200, { terminal: term });
}

async function termRemove({ res, body }) {
  await removeTerminal(body.sid);
  sendJson(res, 200, { ok: true });
}

async function termSend({ res, body }) {
  try {
    await sendKey(body.sid, body.key);
    sendJson(res, 200, { ok: true });
  } catch (e) {
    sendJson(res, 400, { error: e.message });
  }
}

export const routes = [
  { method: 'GET', path: '/api/term/view', gate: 'authed', handler: termView },
  { method: 'GET', path: '/api/term/cwd', gate: 'authed', handler: termCwd },
  { method: 'GET', path: '/api/term/codeblocks', gate: 'authed', handler: termCodeblocks },
  { method: 'POST', path: '/api/term/add', gate: 'authed', body: true, handler: termAdd },
  { method: 'POST', path: '/api/term/remove', gate: 'authed', body: true, handler: termRemove },
  { method: 'POST', path: '/api/term/send', gate: 'authed', body: true, handler: termSend },
];
