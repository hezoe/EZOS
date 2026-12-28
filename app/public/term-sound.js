/* EZOS ターミナルの通知音(term.js から分離)。
   確認待ち(confirm)と作業終了(idle)の音を鳴らす。公開: EZ.sound.{pon,pop}、EZ.previewSound(設定ビューの試聴用)。
   term.js より前に読み込むこと。 */
'use strict';
(() => {
  /* ---- 確認待ちアラーム音「にゃーん」。タブが選択確認(confirm)状態になった瞬間に鳴らす ----
     音声ファイルは使わず Web Audio でその場生成(CSP安全)。ブラウザは最初のユーザー操作まで
     音を出せないため、初回操作で AudioContext を有効化しておく。 */
  // 確認待ち/作業終了の通知音。音声ファイルは /assets/sounds/ から取得し Web Audio で再生する。
  // 確認音は設定(localStorage: ez_confirm_sound)で切替可能。ブラウザは最初のユーザー操作まで
  // 音を出せないため、初回操作で AudioContext を有効化しておく。
  const SOUND_URL = {
    limitbreak: '/assets/sounds/limitbreak.wav',
    meow: '/assets/sounds/meow.mp3',
  };
  let audioCtx = null;
  const soundBufs = {};        // name -> デコード済みAudioBuffer
  const soundLoading = {};     // name -> 読込中フラグ
  function confirmSound() { return localStorage.getItem('ez_confirm_sound') || 'limitbreak'; }
  function idleSoundOn() { return localStorage.getItem('ez_idle_sound') !== '0'; }
  function loadSound(ac, name) {
    if (!ac || !SOUND_URL[name] || soundBufs[name] || soundLoading[name]) return;
    soundLoading[name] = true;
    fetch(SOUND_URL[name])
      .then((r) => r.arrayBuffer())
      .then((buf) => ac.decodeAudioData(buf, (b) => { soundBufs[name] = b; }, () => { soundLoading[name] = false; }))
      .catch(() => { soundLoading[name] = false; });
  }
  function playBuffer(ac, buf) {
    const src = ac.createBufferSource();
    src.buffer = buf;
    const g = ac.createGain();
    g.gain.value = 0.45; // 音量控えめ
    src.connect(g).connect(ac.destination);
    src.start();
  }
  function ensureAudio() {
    if (!audioCtx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return null;
      try { audioCtx = new AC(); } catch { return null; }
    }
    if (audioCtx.state === 'suspended') audioCtx.resume().catch(() => { /* noop */ });
    const cs = confirmSound();
    if (SOUND_URL[cs]) loadSound(audioCtx, cs); // 現在の確認音を先読み(confirm時に即鳴らせる)
    return audioCtx;
  }
  // 最初のユーザー操作で音声を解禁(自動再生ブロック対策)
  ['pointerdown', 'keydown', 'touchstart'].forEach((ev) =>
    window.addEventListener(ev, ensureAudio, { once: true, passive: true, capture: true }));
  // 設定ビュー(menu.js)から確認音を試聴するためのフック
  window.EZ.previewSound = (name) => {
    const ac = ensureAudio();
    if (!ac || !SOUND_URL[name]) return;
    if (soundBufs[name]) { playBuffer(ac, soundBufs[name]); return; }
    loadSound(ac, name);
    setTimeout(() => { if (soundBufs[name]) playBuffer(ac, soundBufs[name]); }, 400);
  };
  // 確認待ち(confirm)の通知音: 設定で選ばれた音声を再生(off なら鳴らさない)
  function playPon() {
    const ac = ensureAudio();
    if (!ac || ac.state !== 'running') return; // 未解禁なら鳴らさない
    const name = confirmSound();
    if (name === 'off' || !SOUND_URL[name]) return;
    if (!soundBufs[name]) { loadSound(ac, name); return; } // 未デコードなら今回は見送り(次回に備え先読み)
    playBuffer(ac, soundBufs[name]);
  }
  // 作業終了(idle=次のプロンプト入力可)の通知音: 「ポンッ!」という短い電子音を
  // その場で合成(WAV不要・CSP安全)。confirm音と明確に区別するため別の音色にする。
  function playPop() {
    const ac = ensureAudio();
    if (!ac || ac.state !== 'running' || !idleSoundOn()) return; // 未解禁/設定OFFなら鳴らさない
    const t = ac.currentTime;
    const osc = ac.createOscillator();
    const g = ac.createGain();
    osc.type = 'sine';
    osc.frequency.setValueAtTime(660, t);                 // 立ち上がりは高め
    osc.frequency.exponentialRampToValueAtTime(300, t + 0.09); // 「ポンッ」と下がる
    g.gain.setValueAtTime(0.0001, t);
    g.gain.exponentialRampToValueAtTime(0.6, t + 0.008);  // 速いアタック
    g.gain.exponentialRampToValueAtTime(0.0001, t + 0.55); // 余韻を長めに(ポーンッ)
    osc.connect(g).connect(ac.destination);
    osc.start(t);
    osc.stop(t + 0.6);
  }

  window.EZ.sound = { pon: playPon, pop: playPop };
})();
