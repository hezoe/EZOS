// ダッシュボードの「すべて対処」で Claude に渡す命令文を作る(純粋関数)。
// 命令の注入を防ぐため、材料は構造化した値だけ: level / cat / code / 絞った target / 数値の引数。
// reason・err・argv・detail・URL などの自由な文は、どの経路でも入れない。文面は code ごとの固定の日本語。

const MAX_ITEMS = 40;
const LEVEL_LABEL = { crit: '異常', warn: '注意', info: '参考' };

/** 対象名: [A-Za-z0-9_.:@/-] だけ・60 文字まで。それ以外は落とす('#' は ':' に置き換え) */
export function safeTarget(v) {
  const s = String(v ?? '').replace(/#/g, ':').replace(/[^A-Za-z0-9_.:@/-]/g, '').slice(0, 60);
  return s || '(不明)';
}

// code ごとの固定の文。{t}=対象、{名前}=許可した数値の引数
const TEMPLATES = {
  cpu_high: 'CPU が高い状態が続いています(平均 {pct}%)。原因のプロセスを特定して対処する',
  mem_low: 'メモリの空きが少なくなっています(空き {availMB} MB)。使用量の多いプロセスを調べて対処する',
  swap_high: 'スワップの使用が多くなっています({pct}%)。原因を調べて対処する',
  disk_full: 'ディスク {t} がほぼ満杯です({pct}%)。大きいものを調べ、触ってはいけないものを避けて空ける',
  disk_high: 'ディスク {t} の使用量が多くなっています({pct}%)。大きいものを調べて整理案を作る',
  reboot_required: 'OS の更新で再起動が必要です。再起動はせず、いつ行うかを浩さんに確認する',
  quarantined: 'サービス {t} が secguard に隔離されています。隔離の理由を secguard の記録で確かめ、誤検知か本物かを判断して報告する(解除は浩さんの許可を得てから)',
  svc_down: 'サービス {t} が応答しません。原因を調べて復旧する',
  svc_slow: 'サービス {t} の応答が遅くなっています({ms} ms)。原因を調べる',
  unit_down: 'サービス {t} のユニットが止まっています。原因を調べて復旧する',
  container_down: '{t} のコンテナが止まっています。原因を調べて復旧する(docker exec は使わない)',
  container_unhealthy: '{t} のコンテナが不健康な状態です。ログで原因を調べる(docker exec は使わない)',
  feed_stale: '{t} のデータの受信が止まっています。受信元と回線を調べる',
  feed_parse_err: '{t} で受信データの解析の失敗が出ています({n} 件)。原因を調べる',
  watchdog_failing: '{t} の見張りが失敗を続けています({fails} 回)。原因を調べる',
  err5xx_burst: '{t} で 5xx が急に増えています(10 分で {n} 件)。ログで原因を調べる',
  watcher_down: '見張り役 {t} が止まっています。原因を調べて復旧する',
  timer_stopped: '定期実行 {t} が止まっています。原因を調べて有効に戻す',
  unit_failed: 'ユニット {t} が失敗しています。ログで原因を調べて直す(試しの実行は systemd-run --collect を付ける)',
  cert_unknown: '{t} の証明書を確かめられません。原因を調べる',
  cert_expiring: '{t} の証明書の期限が近づいています(残り {days} 日)。更新の仕組みを確かめて更新する',
  vuln_new_high: '{t} に新しい重大な脆弱性が見つかっています({n} 件)。内容を調べて対応案を作る',
  remote_web_block: '別ホスト {t} で Web 攻撃を遮断中です({n} 件)。状況を確認して報告する',
  site_down: 'セキュリティの対象のサイト {t} が応答しません。原因を調べて復旧する',
  updates_pending: 'OS の更新が {n} 件あります。内容を確認し、再起動を伴うものは浩さんに確認する',
  backup_stale: 'バックアップ {t} が古くなっています。原因を調べて取り直す',
  remote_failing: '別ホスト {t} の見張りが失敗しています({checks} 件)。原因を調べる',
  receiver_offline: '受信機 {t} が切れています。切り分けて報告する(受信機の更新はしない)',
  svc_discovered: '新しいサービス {t} が自動登録されました。台帳とセキュリティ監視(学習中の期間)の登録内容を確かめる',
};
// 数値として渡してよい引数(code ごとに、テンプレートで使うものだけ)
const NUM_ARGS = ['pct', 'availMB', 'ms', 'n', 'fails', 'days', 'checks'];

function numArg(args, k) {
  const v = args ? args[k] : undefined;
  if (Array.isArray(v) && k === 'checks') return v.length;   // 失敗した確認の名前は出さず、件数だけ
  return typeof v === 'number' && Number.isFinite(v) ? Math.round(v) : '?';
}

/** 1 件の文。知らない code は定型文だけ(自由文は入れない) */
export function issueLine(i) {
  const tpl = TEMPLATES[i.code] || '項目 {t} を調べて対処する';
  let s = tpl.replace('{t}', `「${safeTarget(i.target)}」`);
  for (const k of NUM_ARGS) s = s.replace(`{${k}}`, String(numArg(i.args, k)));
  return s;
}

/**
 * status(collector の JSON)から命令文を作る。対象がなければ null。
 * 返り値: { text(1 行), count(含めた件数), skipped(上限で省いた件数) }
 */
export function buildFixPrompt(status) {
  const all = (status && Array.isArray(status.issues) ? status.issues : [])
    .filter((i) => i && ['crit', 'warn', 'info'].includes(i.level) && typeof i.code === 'string' && i.cat !== 'git');
  const order = { crit: 0, warn: 1, info: 2 };
  all.sort((a, b) => order[a.level] - order[b.level]);
  if (!all.some((i) => i.level !== 'info')) return null;
  const items = all.slice(0, MAX_ITEMS);
  const list = items.map((i, n) => `(${n + 1}) [${LEVEL_LABEL[i.level]}] ${issueLine(i)}`).join(' ');
  const text =
    'EZOS ダッシュボードの「要対応」を対処してください。次の項目を重い順に調べ、直せるものは直し、結果を短く報告してください。' +
    '浩さんの決まり(メモリ)に必ず従うこと。ダウンタイムを伴う再起動・OS の再起動・コミットや push・受信機の更新など、' +
    '浩さんの許可が要る作業は実行せず、何をしたいかを示して確認してください。公開サービスのコンテナに docker exec はしないこと。' +
    `項目: ${list}` + (all.length > items.length ? ` ほか ${all.length - items.length} 件(最初に上の分を片付けてください)` : '');
  return { text, count: items.length, skipped: all.length - items.length };
}
