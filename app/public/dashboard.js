/* EZOS ダッシュボード(2026-12-04)
   運用しているサービスの健全性を絵と一覧で見せる(見るだけ・AI は使わない)。
   値は root で動く ezos-dashboard-collector が数秒ごとに書く JSON を、/api/dashboard/stream(SSE)で受け取る。
   画面の文字はすべて textContent で入れる(サービス名・コミットの題名などをそのまま HTML にしない)。 */
'use strict';
(function () {
  const t = (k, v) => window.EZ.t('dash.' + k, v);
  const root = document.getElementById('dash-root');
  const LV = { crit: 0, warn: 1, info: 2, ok: 3, unknown: 4 };
  const PREF = 'ezdash:';
  const pref = (k, d) => { try { const v = localStorage.getItem(PREF + k); return v === null ? d : JSON.parse(v); } catch { return d; } };
  const setPref = (k, v) => { try { localStorage.setItem(PREF + k, JSON.stringify(v)); } catch { /* 保存できなくても動く */ } };

  let data = null, lastRecv = 0, connected = false, noData = false, needLogin = false, errCount = 0;
  let onlyProblems = pref('onlyProblems', false), showAllCommits = false, showInfo = pref('showInfo', false);
  let drawerSvc = null, pendingRender = false;

  /* ---------- 小道具 ---------- */
  function el(tag, attrs, ...kids) {
    const e = document.createElement(tag);
    if (attrs) for (const [k, v] of Object.entries(attrs)) {
      if (v === undefined || v === null || v === false) continue;
      if (k === 'class') e.className = v;
      else if (k === 'text') e.textContent = v;
      else if (k === 'style') e.setAttribute('style', v);
      else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
      else if (k === 'dataset') Object.assign(e.dataset, v);
      else e.setAttribute(k, v === true ? '' : v);
    }
    for (const c of kids.flat()) if (c !== null && c !== undefined && c !== false) e.append(c instanceof Node ? c : String(c));
    return e;
  }
  const svgEl = (tag, attrs) => { const e = document.createElementNS('http://www.w3.org/2000/svg', tag); for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v); return e; };
  const fmtN = (n) => n == null ? '–' : Number(n).toLocaleString();
  function fmtAgo(sec) {
    if (sec == null || !isFinite(sec)) return '–';
    sec = Math.max(0, Math.round(sec));
    if (sec < 60) return t('ago.sec', { n: sec });
    if (sec < 3600) return t('ago.min', { n: Math.floor(sec / 60) });
    if (sec < 86400 * 2) return t('ago.hour', { n: Math.floor(sec / 3600) });
    return t('ago.day', { n: Math.floor(sec / 86400) });
  }
  function fmtDur(sec) {
    if (!sec && sec !== 0) return '–';
    const d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60);
    return d ? t('dur.dh', { d, h }) : h ? t('dur.hm', { h, m }) : t('dur.m', { m });
  }
  function fmtRate(bps) {
    if (bps == null) return '–';
    const u = ['B/s', 'KB/s', 'MB/s', 'GB/s']; let i = 0, v = bps;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return (v >= 10 || i === 0 ? Math.round(v) : v.toFixed(1)) + ' ' + u[i];
  }
  const fmtClock = (ts) => { if (!ts) return '–'; const d = new Date(ts * 1000); return `${d.getMonth() + 1}/${d.getDate()} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`; };
  const lvClass = (lv) => 'lv-' + (lv || 'unknown');
  const worst = (arr) => arr.reduce((w, l) => (LV[l] ?? 4) < (LV[w] ?? 4) ? l : w, 'ok');
  // サービスの状態の文字(隔離中は段階ではなく「隔離中」)
  const stateText = (s) => t(s.quarantined ? 'state.quarantined' : 'lvl.' + s.level);
  // 札の CSS 選択子(id が @ で始まるものは土台の札)
  const nodeSel = (id) => id.startsWith('@') ? `[data-node="${CSS.escape(id)}"]` : `.tile[data-svc="${CSS.escape(id)}"]`;
  // 直近 5 分の 1 分あたりの件数
  const rpm5 = (a) => ((a && a.perMin) || []).slice(-5).reduce((x, y) => x + y, 0) / 5;

  // 小さな折れ線(負の値=失敗は赤い印)
  function spark(values, { w = 120, h = 28, max, cls = '', fail = true } = {}) {
    const s = svgEl('svg', { class: 'spark ' + cls, viewBox: `0 0 ${w} ${h}`, preserveAspectRatio: 'none', 'aria-hidden': 'true' });
    const v = (values || []).map((x) => (typeof x === 'number' ? x : 0));
    if (!v.length) return s;
    const top = max || Math.max(1, ...v.filter((x) => x >= 0));
    const step = v.length > 1 ? w / (v.length - 1) : w;
    let d = '';
    v.forEach((x, i) => { const y = h - 1 - (Math.max(0, x) / top) * (h - 3); d += (i ? 'L' : 'M') + (i * step).toFixed(1) + ' ' + y.toFixed(1); });
    s.append(svgEl('path', { d: d + `L${w} ${h}L0 ${h}Z`, class: 'spark-fill' }), svgEl('path', { d, class: 'spark-line' }));
    if (fail) v.forEach((x, i) => { if (x < 0) s.append(svgEl('rect', { x: Math.max(0, i * step - 1), y: 0, width: 2, height: h, class: 'spark-fail' })); });
    return s;
  }
  // 棒グラフ(24 本など)
  function bars(values, { w = 140, h = 30 } = {}) {
    const s = svgEl('svg', { class: 'bars', viewBox: `0 0 ${w} ${h}`, preserveAspectRatio: 'none', 'aria-hidden': 'true' });
    const v = values || [], top = Math.max(1, ...v), bw = w / Math.max(1, v.length);
    v.forEach((x, i) => { const bh = (x / top) * (h - 1); s.append(svgEl('rect', { x: (i * bw + 0.5).toFixed(1), y: (h - bh).toFixed(1), width: Math.max(1, bw - 1).toFixed(1), height: bh.toFixed(1) })); });
    return s;
  }
  function meter(label, pct, sub, lv) {
    const p = Math.max(0, Math.min(100, pct || 0));
    return el('div', { class: 'meter ' + lvClass(lv) },
      el('div', { class: 'meter-head' }, el('span', { text: label }), el('b', { text: pct === null || pct === undefined ? '–' : `${Math.round(p)}%` })),
      el('div', { class: 'meter-bar' }, el('i', { style: `width:${p}%` })),
      sub ? el('div', { class: 'meter-sub', text: sub }) : null);
  }
  function copyBtn(cmd) {
    return el('button', { class: 'copy', type: 'button', title: t('copyTitle'), onclick: (ev) => {
      ev.stopPropagation();
      const b = ev.currentTarget;
      (navigator.clipboard ? navigator.clipboard.writeText(cmd) : Promise.reject()).then(() => {
        b.textContent = t('copied'); setTimeout(() => { b.textContent = t('copy'); }, 1200);
      }).catch(() => { window.prompt(t('copyTitle'), cmd); });
    } }, t('copy'));
  }
  const section = (id, title, ...kids) => el('section', { class: 'card', id }, el('h2', null, title), ...kids);

  /* ---------- L7 と 🛡(セキュリティ監視)の印 ---------- */
  // t() は未登録のキーでキー名をそのまま返すので、そのときは fallback(外から来た短い文字列・textContent で出す)を使う
  const tOr = (k, fallback, v) => { const x = t(k, v); return x === 'dash.' + k ? fallback : x; };
  // L7: HTTP の確認があれば応答の成否、無ければ「L7 なし」+理由
  function l7Mark(s) {
    const l = s.l7;
    if (!l) return null;
    if (l.kind === 'http') {
      const p = s.probe;
      const k = !p ? 'unknown' : p.ok ? 'ok' : 'ng';
      return { cls: k, text: t('l7.' + k), title: t('l7.label') };
    }
    return { cls: 'none', text: t('l7.none'), title: tOr('l7.reason.' + (l.reason || 'no-probe'), l.reason || '') };
  }
  function guardMark(s) {
    const g = s.guard;
    if (!g) return null;
    const why = g.reason ? tOr('guard.reason.' + g.reason, g.reason) : '';
    const text = g.state === 'learning' ? t('guard.learning', { n: g.daysLeft ?? '?' }) : t('guard.' + (g.state || 'none'));
    return { cls: g.state || 'none', text: '🛡 ' + text, title: t('guard.tip') + (g.group ? ` (${g.group})` : '') + (why ? ' · ' + why : ''), why };
  }
  function marks(s) {
    const l = l7Mark(s), g = guardMark(s);
    return el('span', { class: 'marks' },
      l ? el('span', { class: 'mk l7 ' + l.cls, title: l.title, text: l.text }) : null,
      g ? el('span', { class: 'mk guard ' + g.cls, title: g.title, text: g.text + (g.cls === 'none' && g.why ? ` (${g.why})` : '') }) : null);
  }

  /* ---------- 問題の文と戻し方 ---------- */
  function issueText(i) {
    const a = Object.assign({ target: i.target }, i.args || {});
    if (a.since) a.ago = fmtAgo(Date.now() / 1000 - a.since);
    if (a.ageSec !== undefined) a.age = a.ageSec === null ? t('none') : fmtAgo(a.ageSec);
    if (a.hbSec !== undefined) a.hb = a.hbSec === null ? t('none') : fmtAgo(a.hbSec);
    if (Array.isArray(a.checks)) a.checks = a.checks.join(', ');
    if (a.err && a.code === undefined) a.code = a.err;
    if (a.code === null || a.code === undefined) a.code = a.err || '–';
    return t('issue.' + i.code, a);
  }
  function issueHint(i) {
    const a = i.args || {};
    switch (i.code) {
      case 'quarantined': return `sudo secguard-release ${a.qname || i.target}`;
      case 'unit_down': case 'watcher_down': {
        const m = /^([A-Za-z0-9_.-]+):(.+)$/.exec(a.unit || '');   // 別ホストのユニット(<ホスト>:<ユニット>)
        return m ? `ssh ${m[1]} sudo systemctl status ${m[2]}` : `sudo systemctl restart ${a.unit}`;
      }
      case 'feed_stale': case 'feed_parse_err': return 'sudo grep -h "^feed\\|^site" /var/lib/remote-host-watch/*-status.txt';
      case 'unit_failed': return `systemctl status ${a.unit}`;
      case 'container_down': return `sudo docker start ${a.container}`;
      case 'timer_stopped': return `sudo systemctl enable --now ${a.unit}`;
      case 'disk_full': case 'disk_high': return `sudo du -xh ${i.target} --max-depth=2 2>/dev/null | sort -h | tail -15`;
      case 'backup_stale': return 'ls -lt /var/backups/db | head';
      case 'updates_pending': return 'apt list --upgradable';
      case 'uncommitted': return `git -C ~/${a.repo} status`;
      case 'site_down': return /^https?:\/\/[^\s'"`$;|&<>]+$/.test(a.url || '') ? `curl -sI ${a.url}` : '';
      default: return '';
    }
  }

  /* ---------- 骨組み(一度だけ) ---------- */
  const hdr = {};
  function buildFrame() {
    hdr.pill = el('button', { class: 'pill', type: 'button', onclick: () => { const x = document.getElementById('sec-issues'); if (x) x.scrollIntoView({ behavior: 'smooth' }); } });
    hdr.updated = el('span', { class: 'updated' });
    hdr.conn = el('span', { class: 'conn', title: '' });
    hdr.host = el('span', { class: 'host' });
    hdr.problems = el('button', { class: 'tg' + (onlyProblems ? ' on' : ''), type: 'button', 'aria-pressed': String(onlyProblems), onclick: () => {
      onlyProblems = !onlyProblems; setPref('onlyProblems', onlyProblems);
      hdr.problems.classList.toggle('on', onlyProblems); hdr.problems.setAttribute('aria-pressed', String(onlyProblems)); render();
    } }, t('onlyProblems'));
    hdr.full = el('button', { class: 'tg', type: 'button', title: t('fullscreenTitle'), onclick: () => {
      if (document.fullscreenElement) document.exitFullscreen(); else document.documentElement.requestFullscreen?.();
    } }, '⛶ ' + t('fullscreen'));
    const header = el('header', { class: 'top' },
      el('div', { class: 'brand' }, el('span', { class: 'logo', text: '📊' }), el('h1', { text: t('title') }), hdr.host),
      hdr.pill,
      el('div', { class: 'status-line' }, hdr.conn, hdr.updated),
      el('div', { class: 'actions' }, hdr.problems, hdr.full, el('a', { class: 'tg', href: '/', title: t('backTitle') }, '← EZOS')));
    hdr.banner = el('div', { class: 'banner', hidden: true });
    hdr.body = el('main', { class: 'body' });
    hdr.drawer = el('aside', { class: 'drawer', hidden: true, 'aria-live': 'polite' });
    hdr.shade = el('div', { class: 'shade', hidden: true, onclick: closeDrawer });
    root.append(header, hdr.banner, hdr.body, hdr.shade, hdr.drawer);
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeDrawer(); });
  }

  function renderHeader() {
    const d = data;
    hdr.host.textContent = d ? (d.title || '') + (d.host ? ` · ${d.host}` : '') : '';
    const stale = d && Date.now() / 1000 - d.at > 45;
    let lv = d ? d.level : 'unknown', text;
    if (!d) text = t(needLogin ? 'needLogin' : noData ? 'noData' : 'loading');
    else if (stale) { lv = 'warn'; text = t('stale'); }
    else if (d.level === 'crit') text = t('pill.crit', { n: d.counts.crit, w: d.counts.warn });
    else if (d.level === 'warn') text = t('pill.warn', { n: d.counts.warn });
    else text = t('pill.ok');
    hdr.pill.className = 'pill ' + lvClass(lv);
    hdr.pill.textContent = text;
    document.title = (lv === 'crit' ? '🔴 ' : lv === 'warn' ? '🟡 ' : '') + 'EZOS ' + t('title');
    hdr.conn.className = 'conn ' + (connected ? 'on' : 'off');
    hdr.conn.title = connected ? t('connected') : t('reconnecting');
    tickUpdated();
    hdr.banner.hidden = !(needLogin || noData || stale);
    hdr.banner.textContent = needLogin ? t('needLoginLong') : noData ? t('noDataLong') : stale ? t('staleLong', { ago: fmtAgo(Date.now() / 1000 - d.at) }) : '';
    if (needLogin) hdr.banner.append(' ', el('a', { href: '/', text: t('login') }));
  }
  function tickUpdated() {
    hdr.updated.textContent = data ? t('updated', { ago: fmtAgo(Date.now() / 1000 - data.at) }) : '';
  }

  /* ---------- 各まとまり ---------- */
  // その問題のサービスを使っている側(推移的)=影響を受けるもの
  function impactOf(i) {
    const node = i.code === 'receiver_offline' ? '@receivers' : i.code === 'remote_failing' ? '@host:' + i.target : i.target;
    if (i.level === 'info' || !graph.name[node]) return null;
    const ids = [...reach(node, 'inn')];
    return ids.length ? el('span', { class: 'impact', text: t('impact', { names: ids.map((x) => graph.name[x]).join(', ') }) }) : null;
  }
  // 「すべて対処」: サーバーが今の要対応から命令文を作り、EZOS の新しい端末の Claude に送る。
  // 返った端末は、EZOS 本体のタブ(BroadcastChannel)に選ばせる。700 ms 以内に応答が無ければこのタブで開く
  let fixBusy = false;
  function openTerm(sid) {
    let answered = false, bc = null;
    const go = () => { if (bc) bc.close(); if (!answered) location.href = '/?term=' + encodeURIComponent(sid); };
    try {
      bc = new BroadcastChannel('ezos');
      bc.onmessage = (e) => { if (e.data && e.data.type === 'ezos-term-ack' && e.data.sid === sid) { answered = true; bc.close(); } };
      bc.postMessage({ type: 'ezos-open-term', sid });
    } catch { bc = null; }
    setTimeout(go, 700);
  }
  async function fixAll(n) {
    if (fixBusy || !window.confirm(t('fixallConfirm', { n }))) return;
    fixBusy = true; render();
    try {
      const r = await fetch('/api/dashboard/fixall', { method: 'POST', headers: { 'X-Requested-With': 'ezos', 'Content-Type': 'application/json' }, body: '{}' });
      const j = await r.json().catch(() => ({}));
      if (r.status === 429) window.alert(t('fixallLimit'));
      else if (!r.ok || !j.sid) window.alert(t('fixallErr', { e: j.error || r.status }));
      else openTerm(j.sid);
    } catch (e) { window.alert(t('fixallErr', { e: e.name })); }
    fixBusy = false; render();
  }
  const fixAllButton = (n) => el('button', { class: 'fixall', type: 'button', title: t('fixallTitle'), disabled: fixBusy || null, onclick: () => fixAll(n) },
    '🛠 ' + (fixBusy ? t('fixallBusy') : t('fixall')));

  function renderIssues() {
    const list = (data.issues || []);
    const main = list.filter((i) => i.level !== 'info'), info = list.filter((i) => i.level === 'info');
    const box = section('sec-issues', t('sec.issues'));
    if (main.length) box.firstChild.append(fixAllButton(main.length));
    if (!main.length) box.append(el('p', { class: 'allok' }, '✅ ', t('noIssues')));
    const ul = el('ul', { class: 'issues' });
    const row = (i) => {
      const hint = issueHint(i);
      return el('li', { class: lvClass(i.level), onclick: i.cat === 'svc' ? () => openDrawer(i.target) : null },
        el('span', { class: 'dot' }),
        el('span', { class: 'cat', text: t('cat.' + i.cat) }),
        el('span', { class: 'msg', text: issueText(i) }),
        impactOf(i),
        hint ? el('span', { class: 'hint' }, el('code', { text: hint }), copyBtn(hint)) : null);
    };
    main.forEach((i) => ul.append(row(i)));
    box.append(ul);
    if (info.length) {
      const det = el('details', { class: 'info-list', open: showInfo || null, ontoggle: (e) => { showInfo = e.currentTarget.open; setPref('showInfo', showInfo); } },
        el('summary', { text: t('infoCount', { n: info.length }) }));
      const ul2 = el('ul', { class: 'issues' }); info.forEach((i) => ul2.append(row(i)));
      det.append(ul2); box.append(det);
    }
    return box;
  }

  /* ---------- つながり(依存)の表 ----------
     data.links = [{from: 使う側, to: 使われる側, label}]。id はサービスの id、または土台の札 @vps / @security / @receivers / @host:<名前> */
  let graph = { out: {}, inn: {}, level: {}, name: {} }, infraNodes = [], focusId = null;
  // 稼働する土台(自動のつながり): 各サービス→その土台の札。設定 host(""=つながない・名前=そのホスト・未指定=このVPS)。
  // 常時描くと土台へ十数本が集まり図が読めないので、札にポインタを乗せたときだけ見せる(依存の判定・⚠依存先には使わない)
  let hostEdges = [];
  // 見張りのつながり(自動): セキュリティ→見張っている相手(service-watchdog のあるサービス・別ホスト・受信機)。
  // セキュリティの札にポインタ(タップ)したときだけ見せる
  let watchEdges = [];
  function computeInfra() {
    const d = data, r = d.resources || {}, sec = d.security || {}, o = d.others || {};
    const hn = d.hostNames || {};   // 土台の札の表示名(設定の hostNames。"@vps"=このVPS、別ホストはホスト名で)
    const resLv = worst((d.issues || []).filter((i) => i.cat === 'res' && i.level !== 'info').map((i) => i.level));
    const secLv = worst((d.issues || []).filter((i) => i.cat === 'sec' && i.level !== 'info').map((i) => i.level));
    const wOn = (d.watchers || []).filter((w) => w.active === 'active').length, wAll = (d.watchers || []).length;
    const vr = o.vpnReceivers, og = o.ognReceivers;
    const nodes = [
      { id: '@vps', icon: '🖥️', name: hn['@vps'] || t('vps'), lv: resLv, target: 'sec-res', lines: [`CPU ${r.cpu ?? '–'}%`, `${t('mem')} ${r.mem ? Math.round(r.mem.usedPct) : '–'}%`,
        `${t('disk')} ${r.disks && r.disks[0] ? Math.round(r.disks[0].usedPct) : '–'}%`] },
      { id: '@security', icon: '🛡️', name: t('security'), lv: secLv, target: 'sec-sec', lines: [t('quarantineN', { n: (sec.quarantine || []).length }),
        t('bansN', { n: sec.bans ? sec.bans.active : '–' }), t('watchersN', { on: wOn, all: wAll })] },
      ...(o.remoteHosts || []).map((h) => ({ id: '@host:' + h.name, icon: '🗄️', name: hn[h.name] || h.name, lv: h.failing.length ? 'crit' : 'ok', target: 'sec-etc',
        lines: [h.failing.length ? t('failingN', { n: h.failing.length }) : t('checksOk', { n: Object.keys(h.checks).length })] })),
    ];
    if (vr || og) nodes.push({ id: '@receivers', icon: '📡', name: t('receivers'), lv: vr && vr.offline.some((x) => !x.quiet) ? 'warn' : 'ok', target: 'sec-etc',
      lines: [vr ? t('vpnRecv', { on: vr.online, all: vr.online + vr.offline.length }) : null, og ? t('ognRecv', { on: og.online, all: og.total }) : null].filter(Boolean) });
    return nodes;
  }
  function buildGraph() {
    infraNodes = computeInfra();
    const g = { out: {}, inn: {}, level: {}, name: {} };
    for (const s of data.services || []) { g.level[s.id] = s.level; g.name[s.id] = s.name; }
    for (const n of infraNodes) { g.level[n.id] = n.lv; g.name[n.id] = n.name; }
    for (const l of data.links || []) { if (!g.name[l.from] || !g.name[l.to]) continue; (g.out[l.from] ||= []).push(l); (g.inn[l.to] ||= []).push(l); }
    graph = g;
    const dup = new Set((data.links || []).map((l) => l.from + '>' + l.to));
    hostEdges = [];
    for (const s of data.services || []) {
      let h = s.host != null ? s.host : (s.remote || '@vps');
      if (h === '') continue;
      if (!h.startsWith('@')) h = '@host:' + h;
      if (!g.name[h] || dup.has(s.id + '>' + h)) continue;   // 設定 links に同じつながりがあればそちら(常時表示)を使う
      hostEdges.push({ from: s.id, to: h });
    }
    watchEdges = [];
    if (g.name['@security']) {
      for (const s of data.services || []) if (s.watched) watchEdges.push({ from: '@security', to: s.id });
      for (const n of infraNodes) if (n.id.startsWith('@host:') || n.id === '@receivers') watchEdges.push({ from: '@security', to: n.id });
    }
  }
  // 推移的にたどる。dir='out' は使っているもの(依存先)、'inn' は使われているもの(影響を受ける側)
  // chain:false のつながり(管理用の VPN など、データの流れでないもの)は、起点に直接つながるときだけたどり、その先へは広げない
  function reach(id, dir) {
    const seen = new Set(), st = [[id, true]];
    while (st.length) {
      const [x, expand] = st.pop();
      if (!expand) continue;
      for (const l of graph[dir][x] || []) {
        if (l.chain === false && x !== id) continue;
        const y = dir === 'out' ? l.to : l.from;
        if (y !== id && !seen.has(y)) { seen.add(y); st.push([y, l.chain !== false]); }
      }
    }
    return seen;
  }
  const badIds = (ids) => [...ids].filter((x) => graph.level[x] === 'crit' || graph.level[x] === 'warn');

  // 依存先が異常/注意のときの札の「⚠ 依存先: 〜」
  function depBadge(id) {
    const bad = badIds(reach(id, 'out'));
    return bad.length ? el('span', { class: 'tile-dep ' + lvClass(worst(bad.map((x) => graph.level[x]))), text: t('depIssue', { names: bad.map((x) => graph.name[x]).join(', ') }) }) : null;
  }

  // 全体の絵: インターネット → 入口 → まとまり別のサービス(つながりを点線で)、その下に土台
  function tile(s) {
    const a = s.access || {}, p = s.probe || {};
    const rpm = rpm5(a);
    return el('button', { class: `tile ${lvClass(s.level)}`, type: 'button', 'data-svc': s.id, onclick: () => openDrawer(s.id),
      onmouseenter: () => setFocus(s.id), onfocus: () => setFocus(s.id), title: `${s.name} — ${t('lvl.' + s.level)}` },
      el('span', { class: 'tile-icon', text: s.icon || '⚙️' }),
      el('span', { class: 'tile-name', text: s.name }),
      el('span', { class: 'tile-state' }, el('span', { class: 'dot' }), stateText(s)),
      el('span', { class: 'tile-meta' }, marks(s),
        s.feed && s.feed.lastRxSec != null ? el('span', { text: t('lastRx', { ago: fmtAgo(s.feed.lastRxSec) }) }) : null,
        s.feed && s.feed.devTotal ? el('span', { text: t('feedDevices', { on: s.feed.devSeen24h ?? '–', all: s.feed.devTotal }) }) : null,
        p.ms != null ? el('span', { text: p.ok ? `${p.ms} ms` : `✕ ${p.code || p.err || ''}` }) : null,
        a.total24h !== undefined ? el('span', { text: t('perDay', { n: fmtN(a.total24h) }) }) : null),
      depBadge(s.id),
      // 受信の札は件数が少ないので 1 時間ごとの棒(24 時間)、ほかは 1 分ごとの線(60 分)
      s.feed && a.perHour ? bars(a.perHour, { w: 110, h: 22 }) : a.perMin ? spark(a.perMin, { w: 110, h: 22, fail: false, cls: 'tile-spark' }) : null,
      el('span', { class: 'flow', dataset: { rpm: String(rpm), web: s.access ? '1' : '' } }));
  }
  function infraNode(n) {
    return el('button', { class: `tile infra ${lvClass(n.lv)}`, type: 'button', 'data-node': n.id,
      onmouseenter: () => setFocus(n.id), onfocus: () => setFocus(n.id),
      onclick: () => { const x = document.getElementById(n.target); if (x) x.scrollIntoView({ behavior: 'smooth' }); } },
      el('span', { class: 'tile-icon', text: n.icon }), el('span', { class: 'tile-name', text: n.name }),
      el('span', { class: 'tile-state' }, el('span', { class: 'dot' }), t('lvl.' + n.lv)),
      el('span', { class: 'tile-meta' }, ...n.lines.map((x) => el('span', { text: x }))),
      depBadge(n.id));
  }
  function renderMap() {
    const d = data, svcs = d.services || [];
    const groups = (d.groups && d.groups.length) ? d.groups : [{ id: 'public', label: t('grp.public') }];
    const nodeGroups = d.nodeGroups || {};
    const gw = d.gateway || {};
    const gwC = (d.containers || []).find((c) => c.name === gw.container);
    const gwLv = !gw.container ? 'ok' : !gwC ? 'unknown' : gwC.state !== 'running' ? 'crit' : 'ok';
    const totalRpm = Object.values(d.access || {}).reduce((x, a) => x + rpm5(a), 0);
    const total24 = Object.values(d.access || {}).reduce((x, a) => x + (a.total24h || 0), 0);
    const map = el('div', { class: 'map' });
    const net = el('div', { class: 'node net', onmouseenter: () => setFocus(null) }, el('span', { class: 'tile-icon', text: '🌐' }),
      el('span', { class: 'tile-name', text: t('internet') }),
      el('span', { class: 'tile-meta' }, el('span', { text: t('rpm', { n: totalRpm.toFixed(totalRpm < 10 ? 1 : 0) }) }), el('span', { text: t('perDay', { n: fmtN(total24) }) })));
    const gate = el('div', { class: `node gate ${lvClass(gwLv)}`, onmouseenter: () => setFocus(null) }, el('span', { class: 'tile-icon', text: gw.icon || '🚪' }),
      el('span', { class: 'tile-name', text: gw.name || t('gateway') }),
      el('span', { class: 'tile-state' }, el('span', { class: 'dot' }), t('lvl.' + gwLv)));
    map.append(el('div', { class: 'lane lane-top' }, net), el('div', { class: 'lane lane-gate' }, gate));
    // 「問題のみ」のときも、異常に関係する札(依存先・影響を受ける側)は残して相関が見えるようにする
    let keep = null;
    if (onlyProblems) {
      keep = new Set();
      for (const id of Object.keys(graph.level)) if (graph.level[id] !== 'ok') { keep.add(id); reach(id, 'out').forEach((x) => keep.add(x)); reach(id, 'inn').forEach((x) => keep.add(x)); }
    }
    const shown = (id) => !keep || keep.has(id);
    const placed = new Set();
    const laneEls = [];   // 作った段 {g, lane}。beside(右に並べる別枠)の組み立てに使う
    for (const g of groups) {
      const order = g.order || [];
      const pos = (id) => { const i = order.indexOf(id); return i < 0 ? 1e3 : i; };
      const items = [
        ...svcs.filter((s) => (s.group || 'public') === g.id).map((s) => ({ id: s.id, make: () => tile(s) })),
        ...infraNodes.filter((n) => nodeGroups[n.id] === g.id).map((n) => ({ id: n.id, make: () => infraNode(n) })),
      ].map((x, i) => ({ ...x, i, linked: !!(graph.out[x.id] || graph.inn[x.id]) }))
        // つながりのある札を先に(下の段)。段は下から積む(wrap-reverse)ので、点線が他の札の裏を通らない
        .sort((a, b) => (b.linked - a.linked) || (pos(a.id) - pos(b.id)) || (a.i - b.i));
      items.forEach((x) => placed.add(x.id));
      const list = items.filter((x) => shown(x.id));
      if (!list.length && onlyProblems) continue;
      const lane = el('div', { class: 'lane lane-group' + (g.outline ? ' lane-outline' : ''), dataset: { group: g.id } }, el('div', { class: 'lane-label', text: g.label || g.id }));
      const grid = el('div', { class: 'tiles' });
      list.forEach((x) => grid.append(x.make()));
      if (!list.length) grid.append(el('div', { class: 'empty', text: t('none') }));
      lane.append(grid); laneEls.push({ g, lane });
    }
    // beside: 別枠(外部システムなど)をほかの段の右に縦に並べる(縦を節約し、狭い画面で全体を俯瞰しやすく)。
    // 相手の段が無いときは普通の段として置く。狭い画面では CSS の折り返しで従来どおり縦積みになる。
    const sides = laneEls.filter((x) => (x.g.beside || []).length);
    const consumed = new Set();
    for (const x of laneEls) {
      if (consumed.has(x.g.id)) continue;
      const side = sides.find((s) => s !== x && !consumed.has(s.g.id) && s.g.beside.includes(x.g.id));
      if (side) {
        const col = el('div', { class: 'lane-col' });
        laneEls.filter((y) => side.g.beside.includes(y.g.id) && !consumed.has(y.g.id) && !(y.g.beside || []).length)
          .forEach((y) => { consumed.add(y.g.id); col.append(y.lane); });
        side.lane.classList.add('lane-side'); consumed.add(side.g.id);
        map.append(el('div', { class: 'lane-row' }, col, side.lane));
      } else {
        consumed.add(x.g.id); map.append(x.lane);
      }
    }
    const base = el('div', { class: 'tiles base' }, ...infraNodes.filter((n) => !placed.has(n.id)).map(infraNode));
    map.append(el('div', { class: 'lane lane-base' }, el('div', { class: 'lane-label', text: t('grp.base') }), base));
    const wrap = el('div', { class: 'map-wrap', onmouseleave: () => setFocus(null) }, map);
    const sample = (cls) => { const s = svgEl('svg', { class: 'legend-line', viewBox: '0 0 40 10', 'aria-hidden': 'true' });
      s.append(svgEl('path', { d: 'M1 5H39', class: cls })); return s; };
    const legend = el('div', { class: 'legend' },
      el('span', null, sample('link lv-ok idle'), t('legendFlow')),
      (d.links || []).length ? el('span', null, sample('dep lv-ok'), t('legendDep')) : null,
      (d.links || []).some((l) => l.chain === false) ? el('span', null, sample('dep weak lv-ok'), t('legendWeak')) : null,
      hostEdges.length ? el('span', null, sample('dep weak lv-ok'), t('legendHost')) : null,
      watchEdges.length ? el('span', null, sample('dep weak lv-ok'), t('legendWatch')) : null,
      (d.links || []).length ? el('span', { class: 'legend-hint', text: t('legendHover') }) : null);
    const box = section('sec-map', t('sec.map'), wrap, legend);
    requestAnimationFrame(() => drawLinks(wrap, map));
    return box;
  }

  // 線: 入口からのアクセス(破線・流れの速さ=量)と、サービス間のつながり(点線・矢印の先=使われる側・色=使われる側の状態)
  function drawLinks(wrap, map) {
    wrap.querySelectorAll('svg.links').forEach((x) => x.remove());
    const box = map.getBoundingClientRect();
    if (!box.width) return;
    const s = svgEl('svg', { class: 'links', width: box.width, height: box.height, viewBox: `0 0 ${box.width} ${box.height}` });
    const rel = (e) => { const r = e.getBoundingClientRect(); return { l: r.left - box.left, t: r.top - box.top, w: r.width, h: r.height, r: r.right - box.left, b: r.bottom - box.top, cx: r.left - box.left + r.width / 2 }; };
    const line = (a, b, cls, rpm, to) => {
      const my = (a[1] + b[1]) / 2;
      const p = svgEl('path', { d: `M${a[0]} ${a[1]} C${a[0]} ${my} ${b[0]} ${my} ${b[0]} ${b[1]}`, class: 'link ' + cls });
      if (to) p.dataset.to = to;
      const dur = rpm > 0 ? Math.max(0.6, Math.min(8, 8 / Math.log2(2 + rpm))) : 0;
      if (dur) p.style.animationDuration = dur + 's'; else p.classList.add('idle');
      s.append(p);
    };
    const net = map.querySelector('.net'), gate = map.querySelector('.gate');
    const totalRpm = [...map.querySelectorAll('.flow')].reduce((x, f) => x + Number(f.dataset.rpm || 0), 0);
    if (net && gate) { const a = rel(net), b = rel(gate); line([a.cx, a.b], [b.cx, b.t], 'lv-ok', totalRpm); }
    // 入口(Caddy)を通るもの(アクセス記録のあるサービス)だけ線を引く
    if (gate) { const g = rel(gate); map.querySelectorAll('.lane-group .tile[data-svc]').forEach((tl) => {
      if (!tl.querySelector('.flow')?.dataset.web) return;
      const lv = (tl.className.match(/lv-\w+/) || ['lv-ok'])[0], r = rel(tl);
      line([g.cx, g.b], [r.cx, r.t], lv, Number(tl.querySelector('.flow')?.dataset.rpm || 0), tl.dataset.svc);
    }); }
    // つながり(依存)
    const defs = svgEl('defs');
    for (const lv of ['ok', 'warn', 'crit', 'info', 'unknown']) {
      const m = svgEl('marker', { id: 'dep-arrow-' + lv, viewBox: '0 0 10 10', refX: '8', refY: '5', markerWidth: '7', markerHeight: '7', orient: 'auto-start-reverse', class: 'mk lv-' + lv });
      m.append(svgEl('path', { d: 'M0 1L9 5L0 9z' })); defs.append(m);
    }
    s.append(defs);
    const find = (id) => map.querySelector(nodeSel(id));
    // 位置関係: 下へ / 上へ / 同じ段(つながりのある札は段の一番下に並ぶので、下に弧を描く)。sa/sb=線を出す/受ける辺
    const edge = (l, ea, eb) => {
      const A = rel(ea), B = rel(eb);
      const kind = B.t >= A.b - 4 ? 'down' : B.b <= A.t + 4 ? 'up' : 'row';
      return { l, A, B, kind, sa: kind === 'up' ? 't' : 'b', sb: kind === 'down' ? 't' : 'b' };
    };
    const edges = [];
    for (const l of data.links || []) {
      const ea = find(l.from), eb = find(l.to);
      if (!ea || !eb) continue;
      edges.push(edge(l, ea, eb));
    }
    // 稼働する土台・見張り(自動): ふだんは見えない(ポインタで表示)。ラベルは付けない(凡例で説明)。
    // 土台の線=ただ使っているだけなので矢印なし・土台の札の辺の中心に集線(fixB)。
    // 見張りの線=見ている向きの矢印あり・セキュリティの札の辺の中心から発射(fixA)。(2026-12-04 浩さん指定)
    for (const [he, isWatch] of [...hostEdges.map((e) => [e, false]), ...watchEdges.map((e) => [e, true])]) {
      const ea = find(he.from), eb = find(he.to);
      if (!ea || !eb) continue;
      edges.push(Object.assign(edge({ from: he.from, to: he.to, chain: false, host: true, watch: isWatch }, ea, eb), { fixA: isWatch, fixB: !isWatch }));
    }
    // 同じ札の同じ辺に複数つながるときは、相手の位置の順に少しずつずらす
    const slots = {};
    const slot = (id, side, other, e) => { (slots[id + side] ||= []).push({ other, e }); };
    // 集線する端(fixA/fixB)はずらしの対象にしない(辺の中心に固定)
    edges.forEach((e) => { if (!e.fixA) slot(e.l.from, e.sa, e.B.cx, e); if (!e.fixB) slot(e.l.to, e.sb, e.A.cx, e); });
    const off = new Map();
    for (const list of Object.values(slots)) {
      list.sort((x, y) => x.other - y.other);
      list.forEach((x, i) => off.set(x, (i - (list.length - 1) / 2)));
    }
    const offOf = (id, side, e) => { const list = slots[id + side]; const x = list.find((y) => y.e === e); return off.get(x) || 0; };
    for (const e of edges) {
      const { A, B, l } = e;
      const ax = e.fixA ? A.cx : A.cx + offOf(l.from, e.sa, e) * Math.min(34, A.w * 0.18);
      const bx = e.fixB ? B.cx : B.cx + offOf(l.to, e.sb, e) * Math.min(34, B.w * 0.18);
      const ay = e.sa === 'b' ? A.b : A.t, by = e.sb === 'b' ? B.b + 2 : B.t - 2;
      let c1, c2;
      if (e.kind === 'row') { const h = Math.min(44, 20 + Math.abs(bx - ax) * 0.08); c1 = [ax, ay + h]; c2 = [bx, by + h]; }
      else { const my = (ay + by) / 2; c1 = [ax, my]; c2 = [bx, my]; }
      const lv = graph.level[l.to] || 'unknown';
      // rev: 送り込み(push)などは矢印だけ逆向き=データが届く向き(マーカーは auto-start-reverse なので start 側で反転)。
      // 稼働する土台の線(host かつ watch でない)は矢印なし
      const attrs = { d: `M${ax} ${ay} C${c1[0]} ${c1[1]} ${c2[0]} ${c2[1]} ${bx} ${by}`,
        class: `dep lv-${lv}${lv === 'crit' || lv === 'warn' ? ' alert' : ''}${l.chain === false ? ' weak' : ''}${l.host ? ' host' : ''}` };
      if (!(l.host && !l.watch)) attrs[l.rev ? 'marker-start' : 'marker-end'] = `url(#dep-arrow-${lv})`;
      const p = svgEl('path', attrs);
      p.dataset.from = l.from; p.dataset.to = l.to;
      s.append(p);
      if (l.label) {
        const mx = (ax + 3 * c1[0] + 3 * c2[0] + bx) / 8, my = (ay + 3 * c1[1] + 3 * c2[1] + by) / 8;
        const tx = svgEl('text', { x: mx.toFixed(1), y: (my + 4).toFixed(1), class: `dep-label lv-${lv}`, 'text-anchor': 'middle' });
        tx.textContent = l.label; tx.dataset.from = l.from; tx.dataset.to = l.to;
        s.append(tx);
      }
    }
    map.prepend(s);
    applyFocus(map);
  }
  // 札にポインタを乗せたら、つながっているもの(推移的に・両方向)だけを強調する
  function setFocus(id) {
    if (focusId === id) return;
    focusId = id;
    const m = document.querySelector('.map'); if (m) applyFocus(m);
  }
  function applyFocus(map) {
    const f = focusId && graph.name[focusId] && map.querySelector(nodeSel(focusId)) ? focusId : null;
    map.classList.toggle('focus', !!f);
    map.querySelectorAll('.hl').forEach((e) => e.classList.remove('hl'));
    if (!f) return;
    const up = reach(f, 'out'), down = reach(f, 'inn'), rel = new Set([f, ...up, ...down]);
    map.querySelectorAll('[data-svc],[data-node]').forEach((e) => { if (rel.has(e.dataset.svc || e.dataset.node)) e.classList.add('hl'); });
    // 線は「f からたどれる道」にあるものだけ(f より上流どうし・下流どうしの線)
    map.querySelectorAll('svg.links .dep, svg.links .dep-label').forEach((e) => {
      const a = e.dataset.from, b = e.dataset.to;
      if ((a === f || up.has(a)) && up.has(b) || (b === f || down.has(b)) && down.has(a)) e.classList.add('hl');
    });
    map.querySelectorAll('svg.links .link').forEach((e) => { if (e.dataset.to === f) e.classList.add('hl'); });
    // 稼働する土台・見張り(自動のつながり): ポインタの札に直接つながる分は、どちらの端の札からでも見せる
    // (トラブル時にどの札からでも関連がたどれるように。2026-12-04 浩さん指示)。
    const show = [...hostEdges, ...watchEdges].filter((e) => e.from === f || e.to === f);
    if (show.length) {
      const key = (a, b) => a + '>' + b;
      const ks = new Set(show.map((e) => key(e.from, e.to)));
      map.querySelectorAll('svg.links .dep.host').forEach((p) => { if (ks.has(key(p.dataset.from, p.dataset.to))) p.classList.add('hl'); });
      for (const e of show) {
        const other = e.from === f ? e.to : e.from;
        const eo = map.querySelector(nodeSel(other));
        if (eo) eo.classList.add('hl');
      }
    }
  }

  function renderResources() {
    const r = data.resources || {}, h = r.hist || {};
    const lv = (code, mount) => { const i = (data.issues || []).find((x) => x.code === code || (x.cat === 'res' && x.target === mount)); return i ? i.level : 'ok'; };
    const m = r.mem || {}, sw = r.swap || {};
    const box = section('sec-res', t('sec.res'));
    const meters = el('div', { class: 'meters' },
      meter('CPU', r.cpu, t('loadAvg', { a: (r.load || []).join(' / '), n: r.ncpu }), lv('cpu_high')),
      meter(t('mem'), m.usedPct, t('memSub', { avail: fmtN(m.availMB), total: fmtN(m.totalMB) }), lv('mem_low')),
      sw.totalMB ? meter(t('swap'), sw.usedPct, `${fmtN(sw.usedMB)} / ${fmtN(sw.totalMB)} MB`, lv('swap_high')) : null,
      ...(r.disks || []).map((dk) => meter(`${t('disk')} ${dk.mount}`, dk.usedPct, t('diskSub', { avail: dk.availGB, size: dk.sizeGB }), lv('', dk.mount))));
    const charts = el('div', { class: 'charts' },
      el('div', { class: 'chart' }, el('div', { class: 'chart-h' }, el('span', { text: t('cpu1h') }), el('b', { text: `${r.cpu ?? '–'}%` })), spark(h.cpu, { w: 300, h: 50, max: 100, fail: false })),
      el('div', { class: 'chart' }, el('div', { class: 'chart-h' }, el('span', { text: t('mem1h') }), el('b', { text: `${m.usedPct ?? '–'}%` })), spark(h.mem, { w: 300, h: 50, max: 100, fail: false })),
      el('div', { class: 'chart' }, el('div', { class: 'chart-h' }, el('span', { text: t('net1h') }),
        el('b', { text: `↓${fmtRate(r.net?.rxBps)} ↑${fmtRate(r.net?.txBps)}` })), spark(h.rx, { w: 300, h: 50, fail: false, cls: 'rx' })));
    box.append(meters, charts, el('p', { class: 'sub' }, t('uptime', { d: fmtDur(r.uptimeSec) }),
      r.rebootRequired ? el('span', { class: 'badge lv-warn', text: t('rebootReq') }) : null));
    return box;
  }

  function renderServices() {
    const box = section('sec-svc', t('sec.svc'));
    const list = (data.services || []).filter((s) => !onlyProblems || s.level !== 'ok')
      .sort((a, b) => (LV[a.level] - LV[b.level]) || a.name.localeCompare(b.name));
    const table = el('table', { class: 'svc' }, el('thead', null, el('tr', null,
      ...['col.name', 'col.state', 'col.resp', 'col.proc', 'col.mem', 'col.restarts', 'col.access', 'col.err5xx'].map((k) => el('th', { text: t(k) })), el('th'))));
    const tb = el('tbody');
    for (const s of list) {
      const p = s.probe, a = s.access, u = s.units || [], c = s.containers || [];
      const mem = u.reduce((x, y) => x + (y.memMB || 0), 0);
      const restarts = u.reduce((x, y) => x + (y.restarts || 0), 0);
      const localU = u.some((x) => !x.remote);
      tb.append(el('tr', { class: lvClass(s.level), onclick: () => openDrawer(s.id) },
        el('td', { class: 'nm' }, el('span', { class: 'ico', text: s.icon || '⚙️' }), s.name, marks(s)),
        el('td', null, el('span', { class: 'dot' }), stateText(s)),
        el('td', null, p ? el('span', { class: 'resp' }, p.ok ? `${p.ms} ms` : `✕ ${p.code || p.err || ''}`, spark(p.hist, { w: 70, h: 16 })) : '–'),
        el('td', { class: 'proc' }, ...u.map((x) => el('span', { class: 'chip ' + (x.active === 'active' ? 'ok' : 'bad'), text: (x.remote ? x.remote + ': ' : '') + x.id.replace(/\.service$/, '') })),
          ...c.map((x) => el('span', { class: 'chip ' + (x.state === 'running' ? 'ok' : 'bad'), text: '🐳 ' + x.name }))),
        el('td', { text: localU ? `${fmtN(mem)} MB` : '–' }),
        el('td', { text: localU ? fmtN(restarts) : '–' }),
        el('td', null, a ? el('span', { class: 'acc' }, fmtN(a.total24h), bars(a.perHour, { w: 60, h: 14 })) : '–'),
        el('td', { text: a ? fmtN(a.err5xx24h) : '–' }),
        el('td', null, s.url ? el('a', { href: s.url, target: '_blank', rel: 'noopener', onclick: (e) => e.stopPropagation(), title: s.url }, '↗') : null)));
    }
    table.append(tb);
    box.append(el('div', { class: 'scroll-x' }, table));
    if (!list.length) box.append(el('p', { class: 'allok' }, '✅ ', t('noIssues')));
    return box;
  }

  function renderSecurity() {
    const sec = data.security || {};
    const box = section('sec-sec', t('sec.sec'));
    const cards = el('div', { class: 'cards' });
    // 見張っているサービス(secguard のグループごと。台帳に入ったサービスは自動でここに加わる・2026-12-28)
    const gg = sec.guards || [];
    if (gg.length) {
      const members = (name) => (data.services || []).filter((x) => x.guard && x.guard.group === name).map((x) => x.name);
      const glv = (g) => (g.state === 'quarantined' ? 'crit' : g.state === 'learning' ? 'info' : 'ok');
      cards.append(el('div', { class: 'mini guards ' + lvClass(worst(gg.map(glv))) }, el('h3', { text: '🛡 ' + t('guardGroups') }),
        el('ul', null, ...gg.map((g) => el('li', null, el('span', { class: 'dot ' + lvClass(glv(g)) }), el('b', { text: g.name }),
          el('span', { class: 'mk guard ' + g.state, text: g.state === 'learning' ? t('guard.learning', { n: g.daysLeft ?? '?' }) : t('guard.' + g.state) }),
          el('small', { text: [members(g.name).join(', '), t('guardGroupLine', { n: g.n })].filter(Boolean).join(' · ') }))))));
    }
    // セキュリティの対象(サーバーとサイト・2026-12-26)。セキュリティ対応のときに必ず確かめる先を 1 行ずつ
    const st = sec.targets || [];
    if (st.length) {
      const line = (x) => {
        const parts = [];
        if (x.vuln) parts.push(t('st.vuln', { neu: x.vuln.new, high: x.vuln.high }));
        if (x.cert) parts.push(x.cert.err ? t('st.certErr', { n: x.cert.err }) : t('st.cert', { n: x.cert.minDays }));
        for (const p of x.probes || []) parts.push(t(p.ok ? 'st.probeOk' : 'st.probeNg', { label: p.label, code: p.code ?? p.err ?? '–' }));
        if (x.remote) parts.push(x.remote.failing.length ? t('st.remoteNg', { c: x.remote.failing.join(', ') }) : t('st.remoteOk', { n: x.remote.n }));
        if (x.updates) parts.push(t('st.updates', { n: x.updates }));
        if (x.ledgerOpen) parts.push(t('st.ledger', { n: x.ledgerOpen }));
        return el('li', null, el('span', { class: 'dot ' + lvClass(x.level) }), el('b', { text: x.label }), el('small', { text: parts.join(' · ') }));
      };
      cards.append(el('div', { class: 'mini sectargets ' + lvClass(worst(st.map((x) => x.level))) }, el('h3', { text: '🛡 ' + t('secTargets') }),
        el('ul', null, ...st.map(line))));
    }
    // セキュリティ台帳の保留分(2026-12-26)。対応済み以外を全部並べ、対応待ちは「何を待っているか」、受容は「なぜ受容したか」を添える
    const lg = sec.ledger;
    if (Array.isArray(lg)) {
      const open = lg.filter((x) => !x.accepted), acc = lg.filter((x) => x.accepted);
      const sevCls = (v) => (v === '高' ? 'crit' : v === '中' ? 'warn' : 'info');
      const row = (x) => el('li', { class: x.accepted ? 'acc' : null },
        el('span', { class: 'sev ' + sevCls(x.sev), text: x.sev || '–' }), el('b', { text: x.no }),
        el('span', { class: 'st', text: x.status }), el('span', { class: 'tg', text: x.target }), el('span', { class: 'ti', text: x.title }),
        x.hold ? el('small', { text: t(x.accepted ? 'sl.why' : 'sl.wait', { s: x.hold }) }) : null);
      cards.append(el('div', { class: 'mini secledger ' + (open.length ? 'lv-info' : 'lv-ok') },
        el('h3', { text: '📋 ' + t('secLedger', { open: open.length, acc: acc.length }) }),
        lg.length ? el('ul', null, ...open.map(row), ...acc.map(row)) : el('p', { text: t('sl.none') })));
    }
    const q = sec.quarantine || [];
    cards.append(el('div', { class: 'mini ' + (q.length ? 'lv-crit' : 'lv-ok') }, el('h3', { text: t('quarantine') }),
      q.length ? el('ul', null, ...q.map((x) => el('li', null, el('b', { text: x.name }), ' ', t('since', { ago: fmtAgo(Date.now() / 1000 - x.since) }), el('br'),
        el('small', { text: x.reason }), el('div', { class: 'hint' }, el('code', { text: `sudo secguard-release ${x.name}` }), copyBtn(`sudo secguard-release ${x.name}`))))) : el('p', { text: t('none') })));
    const b = sec.bans;
    cards.append(el('div', { class: 'mini lv-ok' }, el('h3', { text: t('bans') }), el('p', { class: 'big', text: b ? fmtN(b.active) : '–' }),
      b && Object.keys(b.reasons || {}).length ? el('p', { class: 'sub', text: Object.entries(b.reasons).map(([k, v]) => `${k} ${v}`).join(' · ') }) : null));
    const ev = sec.events24h || {};
    cards.append(el('div', { class: 'mini' }, el('h3', { text: t('events24h') }),
      Object.keys(ev).length ? el('div', { class: 'chips' }, ...Object.entries(ev).sort((x, y) => y[1] - x[1]).map(([k, v]) =>
        el('span', { class: 'chip ' + (['quarantine', 'exec_dangerous', 'listen_new', 'egress_block'].includes(k) ? 'bad' : ''), text: `${t('ev.' + k)} ${v}` }))) : el('p', { text: t('none') })));
    const sw = sec.secwatch || {};
    cards.append(el('div', { class: 'mini ' + (Object.values(sw).some((x) => x.newHigh) ? 'lv-warn' : 'lv-ok') }, el('h3', { text: t('vulns') }),
      el('ul', null, ...Object.entries(sw).map(([k, v]) => el('li', null, el('b', { text: k.toUpperCase() }), ' ',
        t('vulnLine', { neu: v.new, high: v.newHigh, total: v.total }), el('br'), el('small', { text: t('checkedAt', { at: String(v.at || '').replace('T', ' ').slice(5, 16) }) }))))));
    const certs = (sec.certs || []).slice().sort((x, y) => (x.days ?? -1) - (y.days ?? -1));
    cards.append(el('div', { class: 'mini ' + (certs.some((c) => c.days === null || c.days < 20) ? 'lv-warn' : 'lv-ok') }, el('h3', { text: t('certs') }),
      el('ul', { class: 'certs' }, ...certs.map((c) => el('li', null, el('span', { text: c.host }), el('b', { class: c.days === null ? 'bad' : c.days < 20 ? 'warn' : '', text: c.days === null ? `✕ ${c.err || ''}` : t('daysLeft', { n: c.days }) }))))));
    const up = sec.updates || {};
    cards.append(el('div', { class: 'mini ' + (up.pending ? 'lv-info' : 'lv-ok') }, el('h3', { text: t('updates') }),
      el('p', { class: 'big', text: up.pending === undefined ? '–' : fmtN(up.pending) }), up.names && up.names.length ? el('p', { class: 'sub', text: up.names.join(', ') }) : null,
      (sec.failedUnits || []).length ? el('p', { class: 'sub bad', text: t('failedUnits', { u: sec.failedUnits.join(', ') }) }) : null));
    const ws = data.watchers || [];
    cards.append(el('div', { class: 'mini ' + (ws.some((w) => w.active !== 'active') ? 'lv-crit' : 'lv-ok') }, el('h3', { text: t('watchers') }),
      el('ul', { class: 'watchers' }, ...ws.map((w) => el('li', null, el('span', { class: 'dot ' + (w.active === 'active' ? 'ok' : 'bad') }), el('span', { text: w.id }),
        w.lastTrigger && w.lastTrigger !== 'n/a' ? el('small', { text: ' ' + t('lastRun', { at: w.lastTrigger.replace(/^\w+ /, '').slice(5, 16) }) }) : null)))));
    box.append(cards);
    const recent = sec.recent || [];
    if (recent.length) {
      box.append(el('details', { class: 'timeline' }, el('summary', { text: t('recentEvents', { n: recent.length }) }),
        el('ul', null, ...recent.map((x) => el('li', null, el('time', { text: fmtClock(x.ts) }), el('span', { class: 'chip', text: t('ev.' + x.kind) }), el('span', { text: x.summary }))))));
    }
    return box;
  }

  function renderCommits() {
    const all = data.commits || [];
    const pending = all.filter((c) => c.dirty || c.ahead || c.behind);
    const box = section('sec-git', t('sec.git'));
    box.append(el('p', { class: 'sub', text: t('gitSummary', { all: all.length, pend: pending.length }) }));
    const list = showAllCommits ? all : pending;
    if (list.length) {
      const tb = el('tbody');
      list.forEach((c) => tb.append(el('tr', { class: c.dirty || c.ahead ? 'lv-info' : '' },
        el('td', { class: 'nm', text: c.name }), el('td', { text: c.branch }),
        el('td', null, c.dirty ? el('span', { class: 'badge lv-info', text: t('dirtyN', { n: c.dirty }) }) : '–'),
        el('td', null, c.ahead ? el('span', { class: 'badge lv-warn', text: t('aheadN', { n: c.ahead }) }) : c.upstream ? '✓' : el('small', { text: t('noUpstream') })),
        el('td', { class: 'subj' }, el('small', { text: fmtAgo(c.lastTs ? Date.now() / 1000 - c.lastTs : null) }), ' ', c.lastSubject || ''))));
      box.append(el('div', { class: 'scroll-x' }, el('table', { class: 'git' }, el('thead', null, el('tr', null,
        ...['col.repo', 'col.branch', 'col.dirty', 'col.push', 'col.last'].map((k) => el('th', { text: t(k) })))), tb)));
    } else box.append(el('p', { class: 'allok' }, '✅ ', t('allSynced')));
    box.append(el('button', { class: 'tg', type: 'button', onclick: () => { showAllCommits = !showAllCommits; render(); } }, t(showAllCommits ? 'showPending' : 'showAll')));
    return box;
  }

  // アクセス記録の名前 → そのアクセスを使っているサービスの名前(無ければ記録の名前のまま)
  function siteName(site) {
    const s = (data.services || []).find((x) => (x.logs || []).includes(site));
    return s ? s.name : site;
  }
  function renderAccess() {
    const acc = Object.entries(data.access || {}).filter(([, a]) => a.total24h > 0).sort((x, y) => y[1].total24h - x[1].total24h);
    const box = section('sec-acc', t('sec.acc'));
    const tb = el('tbody');
    acc.forEach(([site, a]) => tb.append(el('tr', { class: a.err5xx10m >= 20 ? 'lv-warn' : '' },
      el('td', { class: 'nm' }, siteName(site), siteName(site) !== site ? el('small', { text: ` ${site}` }) : null), el('td', { text: fmtN(a.total24h) }), el('td', { text: fmtN(a.visitors24h) }),
      el('td', { text: fmtN(a.err5xx24h) }), el('td', null, bars(a.perHour, { w: 160, h: 22 })), el('td', null, spark(a.perMin, { w: 120, h: 22, fail: false })))));
    box.append(el('p', { class: 'sub', text: t('accNote') }), el('div', { class: 'scroll-x' }, el('table', { class: 'acc' },
      el('thead', null, el('tr', null, ...['col.site', 'col.req24', 'col.visitors', 'col.err5xx', 'col.hourly', 'col.minutely'].map((k) => el('th', { text: t(k) })))), tb)));
    return box;
  }

  function renderOthers() {
    const o = data.others || {};
    const box = section('sec-etc', t('sec.etc'));
    const cards = el('div', { class: 'cards' });
    const bk = o.backups || [];
    cards.append(el('div', { class: 'mini ' + (bk.some((b) => !b.ok) ? 'lv-warn' : 'lv-ok') }, el('h3', { text: t('backups') }),
      el('ul', null, ...bk.map((b) => el('li', null, el('span', { class: 'dot ' + (b.ok ? 'ok' : 'bad') }), el('b', { text: b.name }), ' ', b.ageSec === null ? t('none') : t('since', { ago: fmtAgo(b.ageSec) }))))));
    for (const h of o.remoteHosts || []) {
      cards.append(el('div', { class: 'mini ' + (h.failing.length ? 'lv-crit' : 'lv-ok') }, el('h3', { text: `🗄️ ${h.name}` }),
        el('div', { class: 'chips' }, ...Object.entries(h.checks).sort().map(([k, v]) => el('span', { class: 'chip ' + (v ? 'bad' : 'ok'), text: k.replace(/^(unit|http)-/, '').replace(/_+$/, '') })))));
    }
    const vr = o.vpnReceivers, og = o.ognReceivers;
    if (vr || og) {
      cards.append(el('div', { class: 'mini ' + (vr && vr.offline.some((x) => !x.quiet) ? 'lv-warn' : 'lv-ok') }, el('h3', { text: `📡 ${t('receivers')}` }),
        vr ? el('p', null, t('vpnRecv', { on: vr.online, all: vr.online + vr.offline.length }), vr.excluded ? el('small', { text: ' ' + t('excludedN', { n: vr.excluded }) }) : null) : null,
        vr && vr.offline.length ? el('ul', null, ...vr.offline.map((x) => el('li', null, el('span', { class: 'dot ' + (x.quiet ? '' : 'bad') }), x.name, ' ',
          el('small', { text: (x.quiet ? t('quietHours') + ' · ' : '') + t('since', { ago: fmtAgo(Date.now() / 1000 - x.since) }) })))) : null,
        og ? el('p', null, t('ognRecv', { on: og.online, all: og.total })) : null));
    }
    const cs = data.containers || [];
    if (cs.length) cards.append(el('div', { class: 'mini ' + (cs.some((c) => c.state !== 'running') ? 'lv-warn' : 'lv-ok') }, el('h3', { text: '🐳 ' + t('containers') }),
      el('ul', null, ...cs.map((c) => el('li', null, el('span', { class: 'dot ' + (c.state === 'running' ? 'ok' : 'bad') }), el('b', { text: c.name }), ' ', el('small', { text: c.status }))))));
    box.append(cards);
    return box;
  }

  /* ---------- 横から出る詳しい情報(サービス) ---------- */
  function openDrawer(id) { drawerSvc = id; renderDrawer(); }
  function closeDrawer() { drawerSvc = null; hdr.drawer.hidden = true; hdr.shade.hidden = true; }
  function renderDrawer() {
    const s = (data?.services || []).find((x) => x.id === drawerSvc);
    if (!s) { closeDrawer(); return; }
    const dr = hdr.drawer; dr.textContent = '';
    const p = s.probe, a = s.access, issues = (data.issues || []).filter((i) => i.target === s.id);
    dr.append(el('div', { class: 'dr-head ' + lvClass(s.level) }, el('span', { class: 'tile-icon', text: s.icon || '⚙️' }),
      el('div', null, el('h3', { text: s.name }), el('div', { class: 'tile-state' }, el('span', { class: 'dot' }), stateText(s))),
      el('button', { class: 'x', type: 'button', 'aria-label': t('close'), onclick: closeDrawer }, '×')));
    if (s.desc) dr.append(el('p', { class: 'sub', text: s.desc }));
    if (s.url) dr.append(el('p', null, el('a', { href: s.url, target: '_blank', rel: 'noopener', text: s.url + ' ↗' })));
    const l7 = l7Mark(s), gm = guardMark(s);
    dr.append(el('dl', { class: 'svc-facts' },
      l7 ? [el('dt', { text: t('l7.label') }), el('dd', { class: l7.cls, text: l7.text + (l7.cls === 'none' && l7.title ? ` — ${l7.title}` : '') })] : null,
      gm ? [el('dt', { text: t('guard.title') }), el('dd', { class: gm.cls, text: gm.text + (gm.cls === 'none' && gm.why ? ` — ${gm.why}` : '') + (s.guard.group ? ` (${s.guard.group})` : '') })] : null,
      s.origin ? [el('dt', { text: t('originLabel') }), el('dd', { text: t('origin.' + s.origin) + (s.firstSeen ? ' · ' + t('firstSeenAt', { at: new Date(s.firstSeen * 1000).toLocaleString() }) : '') })] : null,
      (s.certs || []).length ? [el('dt', { text: t('certsLabel') }), el('dd', null, ...s.certs.map((c) => el('span', { class: 'chip ' + (c.days === null ? 'bad' : c.days < 20 ? 'warn' : 'ok'),
        text: c.days === null ? `${c.host} ✕` : `${c.host} ${t('daysLeft', { n: c.days })}` })))] : null));
    if (issues.length) dr.append(el('ul', { class: 'issues' }, ...issues.map((i) => { const h = issueHint(i);
      return el('li', { class: lvClass(i.level) }, el('span', { class: 'dot' }), el('span', { class: 'msg', text: issueText(i) }), h ? el('span', { class: 'hint' }, el('code', { text: h }), copyBtn(h)) : null); })));
    const uses = graph.out[s.id] || [], usedBy = graph.inn[s.id] || [];
    if (uses.length || usedBy.length) {
      const item = (id, label, arrow) => { const lv = graph.level[id] || 'unknown';
        return el('li', { class: lvClass(lv) + (id.startsWith('@') ? '' : ' link-item'), onclick: id.startsWith('@') ? null : () => openDrawer(id) },
          el('span', { class: 'dot' }), el('b', { text: `${arrow} ${graph.name[id] || id}` }), ' ', el('small', { text: t('lvl.' + lv) + (label ? ` · ${label}` : '') })); };
      dr.append(el('h4', { text: '🔗 ' + t('relations') }));
      if (uses.length) dr.append(el('p', { class: 'sub', text: t('uses') }), el('ul', { class: 'rel' }, ...uses.map((l) => item(l.to, l.label, '→'))));
      if (usedBy.length) dr.append(el('p', { class: 'sub', text: t('usedBy') }), el('ul', { class: 'rel' }, ...usedBy.map((l) => item(l.from, l.label, '←'))));
    }
    if (p) dr.append(el('h4', { text: t('respHist') }), el('p', { class: 'sub', text: p.ok ? t('respNow', { ms: p.ms, code: p.code }) : t('respFail', { code: p.code || p.err || '' }) }),
      spark(p.hist, { w: 320, h: 40 }));
    const f = s.feed;
    if (f) dr.append(el('h4', { text: '📨 ' + t('feedSection', { label: f.label || '' }) }), el('dl', null,
      el('dt', { text: t('feedLastRx') }), el('dd', { class: f.level === 'crit' ? 'bad' : f.level === 'warn' ? 'warn' : '', text: fmtAgo(f.lastRxSec) }),
      el('dt', { text: t('feedLastHb') }), el('dd', { text: fmtAgo(f.lastHbSec) }),
      el('dt', { text: t('feedRx24') }), el('dd', { text: fmtN(f.rx24h) }),
      el('dt', { text: t('feedDevicesLabel') }), el('dd', { text: f.devTotal ? `${f.devSeen24h ?? '–'} / ${f.devTotal}` : '–' }),
      el('dt', { text: t('feedParseErr') }), el('dd', { class: f.parseErr24h ? 'warn' : '', text: fmtN(f.parseErr24h) })),
    el('p', { class: 'sub', text: t('feedRule', { warn: t('hoursN', { n: Math.round(f.warnSec / 3600) }), crit: t('hoursN', { n: Math.round(f.critSec / 3600) }) }) }));
    for (const u of (s.units || []).filter((x) => x.remote)) dr.append(el('h4', { text: `⚙️ ${u.remote}: ${u.id}` }),
      el('p', { class: 'sub', text: `${t('col.state')}: ${u.active}${u.stale ? ' · ' + t('remoteStale') : ''}` }),
      el('div', { class: 'hint' }, el('code', { text: `ssh ${u.remote} sudo journalctl -u ${u.id} -n 100` }), copyBtn(`ssh ${u.remote} sudo journalctl -u ${u.id} -n 100`)));
    for (const u of (s.units || []).filter((x) => !x.remote)) dr.append(el('h4', { text: '⚙️ ' + u.id }), el('dl', null,
      el('dt', { text: t('col.state') }), el('dd', { text: `${u.active} (${u.sub})` }),
      el('dt', { text: t('activeSince') }), el('dd', { text: u.since || '–' }),
      el('dt', { text: t('col.mem') }), el('dd', { text: u.memMB !== null ? `${fmtN(u.memMB)} MB` : '–' }),
      el('dt', { text: 'CPU' }), el('dd', { text: u.cpuPct != null ? `${u.cpuPct}%` : '–' }),
      el('dt', { text: t('col.restarts') }), el('dd', { text: fmtN(u.restarts) })),
    el('div', { class: 'hint' }, el('code', { text: `journalctl -u ${u.id} -n 100` }), copyBtn(`journalctl -u ${u.id} -n 100`)));
    for (const c of s.containers || []) dr.append(el('h4', { text: '🐳 ' + c.name }), el('p', { class: 'sub', text: `${c.state} · ${c.status}` }),
      el('div', { class: 'hint' }, el('code', { text: `sudo docker logs --tail 100 ${c.name}` }), copyBtn(`sudo docker logs --tail 100 ${c.name}`)));
    if (a) dr.append(el('h4', { text: f ? t('feedPushes') : t('sec.acc') }), el('p', { class: 'sub', text: t(f ? 'pushLine' : 'accLine', { n: fmtN(a.total24h), v: fmtN(a.visitors24h), e: fmtN(a.err5xx24h), e4: fmtN(a.err4xx24h) }) }),
      el('div', { class: 'chart-h' }, el('span', { text: t('col.hourly') })), bars(a.perHour, { w: 320, h: 40 }),
      el('div', { class: 'chart-h' }, el('span', { text: t('col.minutely') })), spark(a.perMin, { w: 320, h: 40, fail: false }));
    const repo = (data.commits || []).find((c) => s.repo && c.name === s.repo);
    if (repo) dr.append(el('h4', { text: '🌿 ' + repo.name }), el('p', { class: 'sub' },
      repo.dirty ? el('span', { class: 'badge lv-info', text: t('dirtyN', { n: repo.dirty }) }) : null, ' ',
      repo.ahead ? el('span', { class: 'badge lv-warn', text: t('aheadN', { n: repo.ahead }) }) : null, ' ',
      t('lastCommit', { ago: fmtAgo(repo.lastTs ? Date.now() / 1000 - repo.lastTs : null) }), el('br'), el('small', { text: repo.lastSubject || '' })));
    dr.hidden = false; hdr.shade.hidden = false;
  }

  /* ---------- 描画 ---------- */
  function render() {
    if (document.hidden) { pendingRender = true; return; }
    pendingRender = false;
    renderHeader();
    if (!data) return;
    const y = window.scrollY;
    buildGraph();
    const b = hdr.body; b.textContent = '';
    b.append(renderIssues(), renderMap(), renderResources(), renderServices(), renderSecurity(), renderCommits(), renderAccess(), renderOthers());
    window.scrollTo(0, y);
    if (drawerSvc) renderDrawer();
  }

  /* ---------- 受け取り(SSE・切れたら自動でつなぎ直す) ---------- */
  function accept(json) {
    try { data = JSON.parse(json); } catch { return; }
    lastRecv = Date.now(); noData = false; needLogin = false; connected = true; errCount = 0;
    render();
  }
  // 401(ログイン切れ)や EZOS の再起動中の 502 では EventSource は諦めて閉じるので、自分でつなぎ直す(間隔は 3 秒→最大 60 秒)
  let es = null, retryMs = 3000;
  function connect() {
    if (!window.EventSource) { poll(); return; }
    es = new EventSource('/api/dashboard/stream');
    es.onmessage = (e) => { retryMs = 3000; accept(e.data); };
    es.addEventListener('nodata', () => { noData = true; connected = true; renderHeader(); });
    es.onopen = () => { connected = true; renderHeader(); };
    es.onerror = () => {
      connected = false; errCount++; renderHeader();
      if (es.readyState !== EventSource.CLOSED) return;   // 自動でつなぎ直している最中
      es.close();
      fetch('/api/dashboard', { headers: { 'X-Requested-With': 'ezos' } }).then((r) => {
        if (r.status === 401) { needLogin = true; renderHeader(); return; }
        setTimeout(connect, retryMs); retryMs = Math.min(retryMs * 2, 60000);
      }).catch(() => { setTimeout(connect, retryMs); retryMs = Math.min(retryMs * 2, 60000); });
    };
  }
  function poll() {
    fetch('/api/dashboard', { headers: { 'X-Requested-With': 'ezos' } }).then((r) => {
      if (r.status === 401) { needLogin = true; renderHeader(); return null; }
      if (r.status === 503) { noData = true; renderHeader(); return null; }
      return r.text();
    }).then((x) => { if (x) accept(x); }).catch(() => { connected = false; renderHeader(); })
      .finally(() => { if (!needLogin) setTimeout(poll, 10000); });
  }

  document.addEventListener('visibilitychange', () => { if (!document.hidden && pendingRender) render(); });
  window.addEventListener('resize', () => { const w = document.querySelector('.map-wrap'), m = document.querySelector('.map'); if (w && m) drawLinks(w, m); });
  setInterval(() => { tickUpdated(); if (data && Date.now() / 1000 - data.at > 45) renderHeader(); }, 1000);

  buildFrame();
  renderHeader();
  connect();
})();
