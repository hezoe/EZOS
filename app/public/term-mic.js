/* EZOS ターミナルの音声入力ボタン(term.js から分離)。
   公開: EZ.setupMic(tab, btn, tabSendRaw)。tabSendRaw は term.js の生入力送信。term.js より前に読み込むこと。 */
'use strict';
(() => {
  const t = (k, v) => (window.EZ && window.EZ.t ? window.EZ.t(k, v) : k); // i18n(i18n.jsが提供)
  const isMobile = window.EZ.view === 'mobile';

  /* ---- 音声入力(Web Speech API)。マイクボタンで開始/停止し、認識結果を入力欄へ ---- */
  function setupMic(tab, btn, tabSendRaw) {
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SR) { btn.disabled = true; btn.title = t('term.micUnsupported'); btn.classList.add('unsupported'); return; }
    let rec = null, recording = false, baseValue = '', finalAcc = '', lastInterim = '', sentLen = 0;
    // OFF時: 確定した音声を差分だけターミナルのカーソルへ挿入する(Gitボタンと同じ
    // bracketed paste。Enterは送らないのでカーソル位置に文字が入るだけ)。
    const streamToTerminal = (text) => { if (text) tabSendRaw(tab, '\x1b[200~' + text + '\x1b[201~'); };
    const startRec = () => {
      rec = new SR();
      rec.lang = 'ja-JP';
      rec.interimResults = true;
      rec.continuous = true;
      baseValue = tab.inputEl.value;
      finalAcc = ''; lastInterim = ''; sentLen = 0;
      rec.onstart = () => { recording = true; btn.classList.add('rec'); btn.textContent = '⏹'; btn.title = t('term.micStop'); };
      rec.onresult = (e) => {
        let interim = '';
        for (let i = e.resultIndex; i < e.results.length; i += 1) {
          const r = e.results[i];
          if (r.isFinal) finalAcc += r[0].transcript; else interim += r[0].transcript;
        }
        lastInterim = interim;
        if (tab.inputOn) {
          // ON: 入力欄へ反映(確定+未確定)。停止時に送信ボタン等で送出できる。
          const added = finalAcc + interim;
          const sep = baseValue && added && !/\s$/.test(baseValue) ? ' ' : '';
          tab.inputEl.value = baseValue + sep + added;
        } else {
          // OFF: 確定した分だけをその都度ターミナルへ流し込む(onendの発火に依存しない)。
          // 未確定(interim)はまだ送らない(後で変化して二重入力になるため)。
          if (finalAcc.length > sentLen) {
            const delta = finalAcc.slice(sentLen);
            sentLen = finalAcc.length;
            streamToTerminal(delta);
          }
        }
      };
      rec.onerror = (e) => {
        const msg = {
          'not-allowed': t('term.micNotAllowed'),
          'service-not-allowed': t('term.micServiceNotAllowed'),
          'network': t('term.micNetwork'),
          'audio-capture': t('term.micNoCapture'),
        }[e.error];
        if (e.error !== 'no-speech' && e.error !== 'aborted') alert(msg || t('term.micError', { error: e.error }));
      };
      rec.onend = () => {
        recording = false; btn.classList.remove('rec'); btn.textContent = '🎤'; btn.title = t('term.mic');
        if (!tab.inputOn) {
          // OFF: 確定分は onresult で逐次ターミナルへ送出済み。停止時に確定化されずに
          // 残った末尾(interim)だけを一度フラッシュして取りこぼしを防ぐ(保険)。
          const tail = (finalAcc + lastInterim).slice(sentLen);
          if (tail) { sentLen += tail.length; streamToTerminal(tail); }
          return;
        }
        baseValue = tab.inputEl.value; // 認識確定分を次回の基準に取り込む
        if (!isMobile) tab.inputEl.focus(); // スマホ: 入力モード(ソフトキーボード)を呼ばない
      };
      try { rec.start(); } catch { /* すでに開始済み */ }
    };
    btn.addEventListener('click', async () => {
      if (recording) { rec.stop(); return; }
      // 先に標準のマイク許可(getUserMedia)を要求し、権限プロンプト表示とエラー切り分けを行う
      if (navigator.mediaDevices?.getUserMedia) {
        try {
          const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
          stream.getTracks().forEach((t) => t.stop()); // 許可確認のみなので即停止
        } catch (err) {
          alert(t('term.micAccessFail', { name: err.name }));
          return;
        }
      }
      startRec();
    });
  }

  window.EZ.setupMic = setupMic;
})();
