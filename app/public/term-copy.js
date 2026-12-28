/* EZOS ターミナルの「選択コピー」と「>_ コマンドコピー」(term.js から分離)。
   公開: EZ.openTermSelect(tab)、EZ.openCmdCopy(tab)。term.js より前に読み込むこと。 */
'use strict';
(() => {
  const t = (k, v) => (window.EZ && window.EZ.t ? window.EZ.t(k, v) : k); // i18n(i18n.jsが提供)
  const { copyText } = window.EZ;

  /* ---- コンソール内容の選択コピー ----
     iPhone等では xterm(canvas/DOM描画)を直接タッチしても iOS標準の選択ポップアップが
     出ない(タッチはスクロールに割り当て済み)。そこで現在の画面テキストを、ネイティブ選択が
     効く <pre>(user-select:text)に写して長押し選択→コピーできるようにする。ワンタップで
     全文コピーするボタンも用意する。 */
  function buildTermText(term) {
    const buf = term.buffer.active;
    const lines = [];
    for (let i = 0; i < buf.length; i += 1) {
      const line = buf.getLine(i);
      lines.push(line ? line.translateToString(true) : '');
    }
    // 先頭・末尾の空行を落とす(見やすさのため)
    let start = 0; let end = lines.length;
    while (start < end && lines[start].trim() === '') start += 1;
    while (end > start && lines[end - 1].trim() === '') end -= 1;
    return lines.slice(start, end).join('\n');
  }
  function openTermSelect(tab) {
    const text = buildTermText(tab.term);
    const wrap = document.createElement('div');
    wrap.className = 'ez-overlay';
    const modal = document.createElement('div');
    modal.className = 'ez-modal wide tw-sel-modal';
    const head = document.createElement('div');
    head.className = 'ez-modal-head';
    const h = document.createElement('h2'); h.textContent = t('term.selectTitle');
    const copyAll = document.createElement('button');
    copyAll.className = 'btn'; copyAll.textContent = t('term.copyAll');
    const x = document.createElement('button');
    x.className = 'ez-modal-x'; x.textContent = '✕'; x.setAttribute('aria-label', t('common.close'));
    head.append(h, copyAll, x);
    const body = document.createElement('div');
    body.className = 'ez-modal-body';
    const hint = document.createElement('div');
    hint.className = 'tw-sel-hint'; hint.textContent = t('term.selectHint');
    // iOS で長押し選択→コピーが最も確実に効くのは読み取り専用 textarea。value に画面テキストを入れる。
    const pre = document.createElement('textarea');
    pre.className = 'tw-selpre'; pre.readOnly = true; pre.value = text;
    pre.setAttribute('autocapitalize', 'off'); pre.setAttribute('autocorrect', 'off');
    pre.setAttribute('spellcheck', 'false'); pre.setAttribute('wrap', 'soft');
    body.append(hint, pre);
    modal.append(head, body);
    wrap.appendChild(modal);
    const close = () => { wrap.remove(); document.removeEventListener('keydown', onEsc); };
    function onEsc(ev) { if (ev.key === 'Escape') close(); }
    x.addEventListener('click', close);
    wrap.addEventListener('mousedown', (e) => { if (e.target === wrap) close(); });
    document.addEventListener('keydown', onEsc);
    copyAll.addEventListener('click', () => {
      copyText(text);
      copyAll.textContent = t('term.copied');
      setTimeout(() => { copyAll.textContent = t('term.copyAll'); }, 1500);
    });
    document.body.appendChild(wrap);
    pre.scrollTop = pre.scrollHeight; // 最新(末尾)を表示
  }

  /* ---- コマンドのコピー( >_ ボタン) ----
     Claude Code は代替画面の TUI で折返し・字下げを自前描画するため、端末画面からの
     コピーでは改行・空白が混ざり、PowerShell 等へ貼ると失敗する。そこでサーバー経由で
     セッション記録(原文)からコードブロックを取り出し、1クリックで原文のままコピーする。 */
  async function openCmdCopy(tab) {
    let blocks = [];
    try {
      const r = await fetch(`/api/term/codeblocks?sid=${encodeURIComponent(tab.sid)}`);
      if (r.ok) blocks = (await r.json()).blocks || [];
    } catch { /* 空のまま下の案内表示に任せる */ }
    const wrap = document.createElement('div');
    wrap.className = 'ez-overlay';
    const modal = document.createElement('div');
    modal.className = 'ez-modal wide cb-modal';
    const head = document.createElement('div');
    head.className = 'ez-modal-head';
    const h = document.createElement('h2'); h.textContent = t('term.cmdTitle');
    const x = document.createElement('button');
    x.className = 'ez-modal-x'; x.textContent = '✕'; x.setAttribute('aria-label', t('common.close'));
    head.append(h, x);
    const body = document.createElement('div');
    body.className = 'ez-modal-body cb-body';
    if (!blocks.length) {
      const empty = document.createElement('div');
      empty.className = 'tw-sel-hint'; empty.textContent = t('term.cmdEmpty');
      body.appendChild(empty);
    }
    for (const blk of blocks) {
      const item = document.createElement('div'); item.className = 'cb-item';
      const meta = document.createElement('div'); meta.className = 'cb-meta';
      if (blk.lang) { const lg = document.createElement('span'); lg.className = 'cb-lang'; lg.textContent = blk.lang; meta.appendChild(lg); }
      if (blk.ts) {
        const tm = document.createElement('span'); tm.className = 'cb-time';
        try { tm.textContent = new Date(blk.ts).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }); } catch { /* noop */ }
        meta.appendChild(tm);
      }
      const sp = document.createElement('span'); sp.className = 'spacer'; meta.appendChild(sp);
      const cp = document.createElement('button'); cp.className = 'btn cb-copy'; cp.textContent = t('term.cmdCopyBtn');
      cp.addEventListener('click', () => {
        copyText(blk.text);
        cp.textContent = t('term.copied');
        setTimeout(() => { cp.textContent = t('term.cmdCopyBtn'); }, 1500);
      });
      meta.appendChild(cp);
      const pre = document.createElement('pre'); pre.className = 'cb-pre'; pre.textContent = blk.text;
      item.append(meta, pre);
      body.appendChild(item);
    }
    modal.append(head, body);
    wrap.appendChild(modal);
    const close = () => { wrap.remove(); document.removeEventListener('keydown', onEsc); };
    function onEsc(ev) { if (ev.key === 'Escape') close(); }
    x.addEventListener('click', close);
    wrap.addEventListener('mousedown', (e) => { if (e.target === wrap) close(); });
    document.addEventListener('keydown', onEsc);
    document.body.appendChild(wrap);
  }

  window.EZ.openTermSelect = openTermSelect;
  window.EZ.openCmdCopy = openCmdCopy;
})();
