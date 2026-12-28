/* EZOS Claude 使用量ウィジェット(term.js から分離)。60 秒ごとに /api/usage を読んで #usage-widget を更新する。
   公開: EZ.initUsageWidget(api)(api は term.js のサーバー API 呼び出し)。term.js より前に読み込むこと。 */
'use strict';
(() => {
  const t = (k, v) => (window.EZ && window.EZ.t ? window.EZ.t(k, v) : k); // i18n(i18n.jsが提供)

  window.EZ.initUsageWidget = (api) => {
    /* ---- Claude 使用量ウィジェット (60秒ポーリング) ---- */
    const usageEl = document.getElementById('usage-widget');
    function fmtReset(epoch) {
      if (!epoch) return '?';
      const d = new Date(epoch * 1000), now = new Date();
      const hm = d.toLocaleTimeString('ja-JP', { hour: '2-digit', minute: '2-digit', timeZone: 'Asia/Tokyo' });
      return d.toDateString() === now.toDateString() ? hm
        : `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
    }
    function usageRow(label, w, now) {
      if (!w) return '';
      const reset = (w.resets_at && w.resets_at < now); // 更新時刻を過ぎている
      const pct = reset ? 0 : Math.min(100, Math.round(w.used_percentage ?? 0));
      const lv = pct >= 90 ? 'crit' : pct >= 70 ? 'warn' : 'ok';
      return `<span class="uw-item" title="${t('term.usageTitle', { label, reset: fmtReset(w.resets_at) })}">
        <span class="uw-label">${label}</span>
        <span class="uw-bar"><i class="${lv}" style="width:${pct}%"></i></span>
        <span class="uw-pct">${pct}%</span>
        <span class="uw-reset">→${fmtReset(w.resets_at)}</span></span>`;
    }
    async function pollUsage() {
      try {
        const { usage, now } = await api('/api/usage');
        if (!usage || !usage.rate_limits) { usageEl.hidden = true; return; }
        const rl = usage.rate_limits;
        usageEl.innerHTML = usageRow('5h', rl.five_hour, now) + usageRow(t('term.usageWeek'), rl.seven_day, now);
        usageEl.hidden = !usageEl.innerHTML;
        const ageMin = Math.floor((now - (usage.collected_at || 0)) / 60);
        usageEl.classList.toggle('stale', ageMin > 30); // 30分以上更新なし=グレー表示
        const ago = ageMin < 1 ? t('term.justNow') : t('term.minAgo', { n: ageMin });
        usageEl.title = t('term.usageUpdated', { ago });
      } catch { /* 次回リトライ */ }
    }
    setInterval(() => { if (!document.hidden) pollUsage(); }, 60000);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) pollUsage(); });
    pollUsage();
  };
})();
