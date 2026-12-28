// ファイルまわりの経路: EZeditor の開いている一覧・アップロード・EZbrowser のファイル操作。
// すべて $HOME 配下に限定(lib/filemgr.js)。fs/* と editor は errors:'message' で、
// 投げられたエラーの status と message をそのまま返す(それ以外の経路は 'server error' に丸める)。
import fs from 'node:fs';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { Transform } from 'node:stream';
import { pipeline } from 'node:stream/promises';
import { readJson, writeJson } from '../lib/store.js';
import { sendJson, audit, L } from '../lib/http.js';
import { getCwd } from '../lib/termstate.js';
import { REAL_ROOT, HttpError, safePath, childPath, childPathNoFollow, isTextFile, statEntry } from '../lib/filemgr.js';

// 衝突回避の時刻印 YYYYMMDDhhmmss
const stamp = () => new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14);

// 権限指定(0〜0o777 の整数)を検証して返す
function parseMode(v) {
  const m = Number(v);
  if (!Number.isInteger(m) || m < 0 || m > 0o777) throw new HttpError(400, '権限指定が不正です');
  return m;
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

/* --- EZeditor で開いているファイル一覧(全デバイス共有・永続) --- */
// 端末タブと同じく「サーバーが正本」。どの端末で開いても同じ開き状態を引き継げる。

function editorGet({ res }) {
  const st = readJson('editor.json', { open: [], active: null });
  sendJson(res, 200, { open: Array.isArray(st.open) ? st.open : [], active: st.active || null });
}

async function editorSet({ res, body }) {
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
}

/* --- ファイルアップロード --- */
// 生バイトを受け取り、指定端末のカレントディレクトリ直下に保存する。
// クエリ ?sid=<端末sid>&name=<元ファイル名>。保存後の絶対パスを返す。
// R-120 (2026-11-11): 本文を丸ごとメモリに持たず(以前は最大 100MB をヒープに積んで OOM の恐れ)、
// サイズを数えながら保存先の一時ファイルへ直接流し、終わったら改名する。同時実行は UPLOAD_MAX_CONCURRENT まで。
const UPLOAD_MAX_BYTES = 100 * 1024 * 1024;   // 1 ファイル上限 100MB
const UPLOAD_MAX_CONCURRENT = 3;              // 同時アップロード数
let uploadsInFlight = 0;

async function upload({ req, res, url }) {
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
    const safeName = `${stamp()}_${clean}`;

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
}

/* --- EZbrowser: ファイルシステム API --- */

async function fsList({ res, url }) {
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
}

async function fsRead({ res, url }) {
  const file = await safePath(url.searchParams.get('path'));
  const st = await fs.promises.stat(file);
  if (!st.isFile()) throw new HttpError(400, 'ファイルではありません');
  if (st.size > 2 * 1024 * 1024) throw new HttpError(413, 'ファイルが大きすぎます (2MB上限)');
  const buf = await fs.promises.readFile(file);
  if (!isTextFile(buf)) { sendJson(res, 415, { error: 'binary' }); return; }
  sendJson(res, 200, { path: file, name: path.basename(file), content: buf.toString('utf8'), mode: st.mode & 0o777 });
}

async function fsWrite({ res, body }) {
  const file = await safePath(body.path);
  const st = await fs.promises.stat(file);
  if (!st.isFile()) throw new HttpError(400, 'ファイルではありません');
  const tmp = file + '.eztmp';
  await fs.promises.writeFile(tmp, String(body.content ?? ''), 'utf8');
  await fs.promises.chmod(tmp, st.mode & 0o7777);   // R-089: 元の権限を引き継ぐ(600の秘密ファイルを644に戻さない)
  await fs.promises.rename(tmp, file);
  const s2 = await fs.promises.stat(file);
  sendJson(res, 200, { ok: true, mtime: s2.mtimeMs });
}

async function fsCreate({ res, body }) {
  const dir = await safePath(body.dir);
  const dest = await uniqueChild(dir, (body.name && String(body.name)) || 'new.txt');
  await fs.promises.writeFile(dest, String(body.content ?? ''), { flag: 'wx' });
  sendJson(res, 200, { ok: true, path: dest, name: path.basename(dest) });
}

async function fsMkdir({ res, body }) {
  const dir = await safePath(body.dir);
  const dest = await uniqueChild(dir, 'new');
  await fs.promises.mkdir(dest);
  sendJson(res, 200, { ok: true, path: dest, name: path.basename(dest) });
}

async function fsRename({ req, res, body }) {
  const dir = await safePath(body.dir);
  const src = await childPathNoFollow(dir, body.name);   // R-090: リンク自体を改名(リンク先を動かさない)
  const dst = await childPath(dir, body.newName, { mustExist: false });
  await fs.promises.rename(src, dst);
  if (body.mode != null) {
    const m = parseMode(body.mode);
    const ls = await fs.promises.lstat(dst);
    if (!ls.isSymbolicLink()) await fs.promises.chmod(dst, m);   // R-090: リンク先の権限を変えない
  }
  audit(req, 'fs_rename', { from: src, to: dst, mode: body.mode ?? null });
  sendJson(res, 200, { ok: true, name: path.basename(dst) });
}

async function fsChmod({ req, res, body }) {
  const dir = await safePath(body.dir);
  const target = await childPathNoFollow(dir, body.name);   // R-090
  const m = parseMode(body.mode);
  if ((await fs.promises.lstat(target)).isSymbolicLink()) throw new HttpError(400, 'シンボリックリンクの権限は変更できません');
  await fs.promises.chmod(target, m);
  audit(req, 'fs_chmod', { target, mode: m.toString(8) });
  sendJson(res, 200, { ok: true, mode: m });
}

async function fsDelete({ req, res, body }) {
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
}

async function fsDownload({ res, url }) {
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
}

const INLINE_TYPES = {
  '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.gif': 'image/gif',
  '.webp': 'image/webp', '.svg': 'image/svg+xml', '.bmp': 'image/bmp', '.ico': 'image/x-icon',
  '.pdf': 'application/pdf',
  '.html': 'text/html; charset=utf-8', '.htm': 'text/html; charset=utf-8',
};

// インライン表示用: 画像/PDF を inline で(正しい Content-Type で)返す。
// PDF は新規タブで開き #page=N で指定ページへ飛べる(AIP項番リンク用)。内蔵PDFビューアは
// ページ移動時に Range で部分取得するため 206 対応が必須(未対応だと先頭ページで止まる)。
// heap(128MB上限)を圧迫しないよう必ずストリーム配信する。
async function fsRaw({ req, res, url }) {
  const dir = await safePath(url.searchParams.get('dir'));
  const target = await childPath(dir, url.searchParams.get('name') || '');
  const st = await fs.promises.stat(target);
  if (!st.isFile()) throw new HttpError(400, 'ファイルではありません');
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
}

async function fsArchive({ req, res, body }) {
  const dir = await safePath(body.dir);
  const names = (Array.isArray(body.names) ? body.names : []).map((n) => path.basename(String(n)));
  if (!names.length) throw new HttpError(400, '対象がありません');
  for (const name of names) await childPath(dir, name); // 各存在＋basename検証
  const fn = names.length === 1 ? `${names[0]}.tar.gz` : `ezbrowser_${stamp()}.tar.gz`;
  res.writeHead(200, {
    'Content-Type': 'application/gzip',
    'Content-Disposition': `attachment; filename*=UTF-8''${encodeURIComponent(fn)}`,
  });
  // シェル非経由(spawn+配列) + -C で親へ移動 + -- でオプション終端 + basenameのみ = 引数注入なし
  const child = spawn('tar', ['-czf', '-', '-C', dir, '--', ...names], { stdio: ['ignore', 'pipe', 'ignore'] });
  child.stdout.pipe(res);
  req.on('close', () => child.kill('SIGKILL'));
  child.on('error', () => { if (!res.headersSent) sendJson(res, 500, { error: 'アーカイブ作成に失敗' }); else res.end(); });
}

const MB4 = 4 * 1024 * 1024;
const M = 'message';
export const routes = [
  { method: 'GET', path: '/api/editor/state', gate: 'authed', handler: editorGet },
  { method: 'POST', path: '/api/editor/state', gate: 'authed', body: 256 * 1024, errors: M, handler: editorSet },
  { method: 'POST', path: '/api/upload', gate: 'authed', handler: upload },
  { method: 'GET', path: '/api/fs/list', gate: 'authed', errors: M, handler: fsList },
  { method: 'GET', path: '/api/fs/read', gate: 'authed', errors: M, handler: fsRead },
  { method: 'POST', path: '/api/fs/write', gate: 'authed', body: MB4, errors: M, handler: fsWrite },
  { method: 'POST', path: '/api/fs/create', gate: 'authed', body: MB4, errors: M, handler: fsCreate },
  { method: 'POST', path: '/api/fs/mkdir', gate: 'authed', body: true, errors: M, handler: fsMkdir },
  { method: 'POST', path: '/api/fs/rename', gate: 'authed', body: true, errors: M, handler: fsRename },
  { method: 'POST', path: '/api/fs/chmod', gate: 'authed', body: true, errors: M, handler: fsChmod },
  { method: 'POST', path: '/api/fs/delete', gate: 'authed', body: true, errors: M, handler: fsDelete },
  { method: 'GET', path: '/api/fs/download', gate: 'authed', errors: M, handler: fsDownload },
  { method: 'GET', path: '/api/fs/raw', gate: 'authed', errors: M, handler: fsRaw },
  { method: 'POST', path: '/api/fs/archive', gate: 'authed', body: true, errors: M, handler: fsArchive },
];
