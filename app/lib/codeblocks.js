// コマンドコピー: 端末の Claude セッション記録(transcript JSONL)から、Claude の応答に
// 含まれるコードブロック(``` … ```)を原文のまま取り出す。
//
// なぜ画面から取らないか: Claude Code は代替画面の TUI で、コマンドの折返しや字下げを
// 自分で描画する。端末側(tmux/xterm)には「本当は1行」という情報が残らないため、画面を
// どうコピーしても改行・空白が混ざる。原文は transcript にそのまま残っているので、そこから取る。
//
// transcript の場所は UserPromptSubmit フック(bin/ez-title.mjs)が端末ごとに
// data/transcripts/ez_<sid>.json へ控える。無い/消えた場合は、端末の現在ディレクトリから
// Claude Code のプロジェクト記録ディレクトリ(~/.claude/projects/<slug>/)を推定し、
// 最終更新が最新の .jsonl を使う(同じディレクトリで複数端末が動いていると他方を拾い得るが、
// フックが一度動けば正確な対応に戻る)。
import fs from 'node:fs';
import path from 'node:path';
import { HOME } from './env.js';
import { getCwd } from './termstate.js';

const TRANSCRIPTS_DIR = new URL('../data/transcripts/', import.meta.url).pathname;
const PROJECTS_ROOT = path.join(HOME, '.claude', 'projects');
const TAIL_BYTES = 4 * 1024 * 1024;   // 記録は巨大になり得るので末尾だけ読む
const BLOCK_MAX = 100 * 1000;         // 1ブロックの上限(表示・クリップボード保護)

const sanitizeSid = (s) => String(s || '').replace(/[^\w-]/g, '').slice(0, 20);

// transcript として読んでよいパスか(~/.claude/projects 配下の .jsonl のみ。
// サイドチャネルはフックが書くので信用できるが、万一の書き換えに備えて境界を守る)
function isTranscriptPath(p) {
  const r = path.resolve(String(p || ''));
  return r.startsWith(PROJECTS_ROOT + path.sep) && r.endsWith('.jsonl');
}

async function transcriptFor(name) {
  // 1) サイドチャネル(フックがプロンプトごとに更新)
  try {
    const j = JSON.parse(fs.readFileSync(path.join(TRANSCRIPTS_DIR, `ez_${name}.json`), 'utf8'));
    if (j.path && isTranscriptPath(j.path) && fs.existsSync(j.path)) return path.resolve(j.path);
  } catch { /* フォールバックへ */ }
  // 2) 現在ディレクトリ → プロジェクト slug → 最新の .jsonl
  const cwd = await getCwd(name);
  if (!cwd) return null;
  const dir = path.join(PROJECTS_ROOT, cwd.replace(/[/.]/g, '-'));
  try {
    let best = null; let bestM = 0;
    for (const f of fs.readdirSync(dir)) {
      if (!f.endsWith('.jsonl')) continue;
      const st = fs.statSync(path.join(dir, f));
      if (st.mtimeMs > bestM) { bestM = st.mtimeMs; best = path.join(dir, f); }
    }
    return best;
  } catch { return null; }
}

async function readTail(file, max = TAIL_BYTES) {
  const st = await fs.promises.stat(file);
  const start = Math.max(0, st.size - max);
  const fh = await fs.promises.open(file, 'r');
  try {
    const buf = Buffer.alloc(st.size - start);
    await fh.read(buf, 0, buf.length, start);
    let s = buf.toString('utf8');
    if (start > 0) s = s.slice(s.indexOf('\n') + 1); // 途中から読んだ先頭の欠け行を捨てる
    return s;
  } finally { await fh.close(); }
}

// 行頭の ``` だけをフェンスとして扱う(文中に書かれた ``` を拾わない)。m フラグで ^=行頭
const FENCE_RE = /^```([^\n`]*)\n([\s\S]*?)^```/gm;

/** 指定 sid の端末で Claude が最近表示したコードブロック一覧(新しい順・最大 limit 件)。
 *  各要素 { lang, text, ts }。text は原文そのまま(末尾の改行だけ除く)。 */
export async function getCodeBlocks(sid, limit = 30) {
  const name = sanitizeSid(sid);
  if (!name) return [];
  const file = await transcriptFor(name);
  if (!file) return [];
  const blocks = [];
  const seen = new Set();   // 同一本文の重複(再掲)は最初の1件だけ
  for (const line of (await readTail(file)).split('\n')) {
    if (!line) continue;
    let d; try { d = JSON.parse(line); } catch { continue; }
    if (d.type !== 'assistant') continue;
    const content = d.message && d.message.content;
    if (!Array.isArray(content)) continue;
    for (const b of content) {
      if (!b || b.type !== 'text' || typeof b.text !== 'string') continue;
      FENCE_RE.lastIndex = 0;
      let m;
      while ((m = FENCE_RE.exec(b.text))) {
        const text = m[2].replace(/\n$/, '').slice(0, BLOCK_MAX);
        if (!text.trim() || seen.has(text)) continue;
        seen.add(text);
        blocks.push({ lang: (m[1] || '').trim().slice(0, 20), text, ts: d.timestamp || null });
      }
    }
  }
  return blocks.slice(-limit).reverse();
}
