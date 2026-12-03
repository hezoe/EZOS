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
  const fmtN = (n) => (n === null || n === undefined) ? '–' : Number(n).toLocaleString();
  function fmtAgo(sec) {
    if (sec === null || sec === undefined || !isFinite(sec)) return '–';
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
    if (bps === null || bps === undefined) return '–';
    const u = ['B/s', 'KB/s', 'MB/s', 'GB/s']; let i = 0, v = bps;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return (v >= 10 || i === 0 ? Math.round(v) : v.toFixed(1)) + ' ' + u[i];
  }
  const fmtClock = (ts) => { if (!ts) return '–'; const d = new Date(ts * 1000); return `${d.getMonth() + 1}/${d.getDate()} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`; };
  const lvClass = (lv) => 'lv-' + (lv || 'unknown');
  const worst = (arr) => arr.reduce((w, l) => (LV[l] ?? 4) < (LV[w] ?? 4) ? l : w, 'ok');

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

  /* ---------- 問題の文と戻し方 ---------- */
  function issueText(i) {
    const a = Object.assign({ target: i.target }, i.args || {});
    if (a.since) a.ago = fmtAgo(Date.now() / 1000 - a.since);
    if (a.ageSec !== undefined) a.age = a.ageSec === null ? t('none') : fmtAgo(a.ageSec);
    if (Array.isArray(a.checks)) a.checks = a.checks.join(', ');
    if (a.err && a.code === undefined) a.code = a.err;
    if (a.code === null || a.code === undefined) a.code = a.err || '–';
    return t('issue.' + i.code, a);
  }
  function issueHint(i) {
    const a = i.args || {};
    switch (i.code) {
      case 'quarantined': return `sudo secguard-release ${a.qname || i.target}`;
      case 'unit_down': case 'watcher_down': return `sudo systemctl restart ${a.unit}`;
      case 'unit_failed': return `systemctl status ${a.unit}`;
      case 'container_down': return `sudo docker start ${a.container}`;
      case 'timer_stopped': return `sudo systemctl enable --now ${a.unit}`;
      case 'disk_full': case 'disk_high': return `sudo du -xh ${i.target} --max-depth=2 2>/dev/null | sort -h | tail -15`;
      case 'backup_stale': return 'ls -lt /var/backups/db | head';
      case 'updates_pending': return 'apt list --upgradable';
      case 'uncommitted': return `git -C ~/${a.repo} status`;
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
  function renderIssues() {
    const list = (data.issues || []);
    const main = list.filter((i) => i.level !== 'info'), info = list.filter((i) => i.level === 'info');
    const box = section('sec-issues', t('sec.issues'));
    if (!main.length) box.append(el('p', { class: 'allok' }, '✅ ', t('noIssues')));
    const ul = el('ul', { class: 'issues' });
    const row = (i) => {
      const hint = issueHint(i);
      return el('li', { class: lvClass(i.level), onclick: i.cat === 'svc' ? () => openDrawer(i.target) : null },
        el('span', { class: 'dot' }),
        el('span', { class: 'cat', text: t('cat.' + i.cat) }),
        el('span', { class: 'msg', text: issueText(i) }),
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

  // 全体の絵: インターネット → 入口 → 公開サービス、その下に まとまり別のサービスと土台
  function tile(s) {
    const a = s.access || {}, p = s.probe || {};
    const rpm = (a.perMin || []).slice(-5).reduce((x, y) => x + y, 0) / 5;
    return el('button', { class: `tile ${lvClass(s.level)}`, type: 'button', 'data-svc': s.id, onclick: () => openDrawer(s.id),
      title: `${s.name} — ${t('lvl.' + s.level)}` },
      el('span', { class: 'tile-icon', text: s.icon || '⚙️' }),
      el('span', { class: 'tile-name', text: s.name }),
      el('span', { class: 'tile-state' }, el('span', { class: 'dot' }), t(s.quarantined ? 'state.quarantined' : 'lvl.' + s.level)),
      el('span', { class: 'tile-meta' },
        p.ms !== undefined && p.ms !== null ? el('span', { text: p.ok ? `${p.ms} ms` : `✕ ${p.code || p.err || ''}` }) : null,
        a.total24h !== undefined ? el('span', { text: t('perDay', { n: fmtN(a.total24h) }) }) : null),
      a.perMin ? spark(a.perMin, { w: 110, h: 22, fail: false, cls: 'tile-spark' }) : null,
      el('span', { class: 'flow', dataset: { rpm: String(rpm), web: s.access ? '1' : '' } }));
  }
  function infraNode(icon, name, lv, lines, target) {
    return el('button', { class: `tile infra ${lvClass(lv)}`, type: 'button', onclick: () => { const x = document.getElementById(target); if (x) x.scrollIntoView({ behavior: 'smooth' }); } },
      el('span', { class: 'tile-icon', text: icon }), el('span', { class: 'tile-name', text: name }),
      el('span', { class: 'tile-state' }, el('span', { class: 'dot' }), t('lvl.' + lv)),
      el('span', { class: 'tile-meta' }, ...lines.map((x) => el('span', { text: x }))));
  }
  function renderMap() {
    const d = data, svcs = d.services || [];
    const vis = (s) => !onlyProblems || s.level !== 'ok';
    const groups = (d.groups && d.groups.length) ? d.groups : [{ id: 'public', label: t('grp.public') }];
    const gw = d.gateway || {};
    const gwC = (d.containers || []).find((c) => c.name === gw.container);
    const gwLv = !gw.container ? 'ok' : !gwC ? 'unknown' : gwC.state !== 'running' ? 'crit' : 'ok';
    const totalRpm = Object.values(d.access || {}).reduce((x, a) => x + (a.perMin || []).slice(-5).reduce((p, q) => p + q, 0) / 5, 0);
    const total24 = Object.values(d.access || {}).reduce((x, a) => x + (a.total24h || 0), 0);
    const map = el('div', { class: 'map' });
    const net = el('div', { class: 'node net' }, el('span', { class: 'tile-icon', text: '🌐' }),
      el('span', { class: 'tile-name', text: t('internet') }),
      el('span', { class: 'tile-meta' }, el('span', { text: t('rpm', { n: totalRpm.toFixed(totalRpm < 10 ? 1 : 0) }) }), el('span', { text: t('perDay', { n: fmtN(total24) }) })));
    const gate = el('div', { class: `node gate ${lvClass(gwLv)}` }, el('span', { class: 'tile-icon', text: gw.icon || '🚪' }),
      el('span', { class: 'tile-name', text: gw.name || t('gateway') }),
      el('span', { class: 'tile-state' }, el('span', { class: 'dot' }), t('lvl.' + gwLv)));
    map.append(el('div', { class: 'lane lane-top' }, net), el('div', { class: 'lane lane-gate' }, gate));
    for (const g of groups) {
      const list = svcs.filter((s) => (s.group || 'public') === g.id && vis(s));
      if (!list.length && onlyProblems) continue;
      const lane = el('div', { class: 'lane lane-group', dataset: { group: g.id } }, el('div', { class: 'lane-label', text: g.label || g.id }));
      const grid = el('div', { class: 'tiles' });
      list.forEach((s) => grid.append(tile(s)));
      if (!list.length) grid.append(el('div', { class: 'empty', text: t('none') }));
      lane.append(grid); map.append(lane);
    }
    // 土台: VPS・見張り・セキュリティ・別ホスト・受信機
    const r = d.resources || {}, sec = d.security || {}, o = d.others || {};
    const resLv = worst((d.issues || []).filter((i) => i.cat === 'res' && i.level !== 'info').map((i) => i.level));
    const secLv = worst((d.issues || []).filter((i) => i.cat === 'sec' && i.level !== 'info').map((i) => i.level));
    const wOn = (d.watchers || []).filter((w) => w.active === 'active').length, wAll = (d.watchers || []).length;
    const rh = o.remoteHosts || [];
    const rhLv = rh.some((h) => h.failing.length) ? 'crit' : rh.length ? 'ok' : 'unknown';
    const vr = o.vpnReceivers, og = o.ognReceivers;
    const rcLv = vr && vr.offline.some((x) => !x.quiet) ? 'warn' : 'ok';
    const base = el('div', { class: 'tiles base' },
      infraNode('🖥️', t('vps'), resLv, [`CPU ${r.cpu ?? '–'}%`, `${t('mem')} ${r.mem ? Math.round(r.mem.usedPct) : '–'}%`,
        `${t('disk')} ${r.disks && r.disks[0] ? Math.round(r.disks[0].usedPct) : '–'}%`], 'sec-res'),
      infraNode('🛡️', t('security'), secLv, [t('quarantineN', { n: (sec.quarantine || []).length }), t('bansN', { n: sec.bans ? sec.bans.active : '–' }),
        t('watchersN', { on: wOn, all: wAll })], 'sec-sec'),
      ...rh.map((h) => infraNode('🗄️', h.name, h.failing.length ? 'crit' : 'ok',
        [h.failing.length ? t('failingN', { n: h.failing.length }) : t('checksOk', { n: Object.keys(h.checks).length })], 'sec-etc')),
      (vr || og) ? infraNode('📡', t('receivers'), rcLv, [vr ? t('vpnRecv', { on: vr.online, all: vr.online + vr.offline.length }) : null,
        og ? t('ognRecv', { on: og.online, all: og.total }) : null].filter(Boolean), 'sec-etc') : null);
    map.append(el('div', { class: 'lane lane-base' }, el('div', { class: 'lane-label', text: t('grp.base') }), base));
    const wrap = el('div', { class: 'map-wrap' }, map);
    const box = section('sec-map', t('sec.map'), wrap);
    requestAnimationFrame(() => drawLinks(wrap, map));
    return box;
  }
  // つながりの線(入口 → 各サービス・インターネット → 入口)。流れの速さはアクセス量
  function drawLinks(wrap, map) {
    wrap.querySelectorAll('svg.links').forEach((x) => x.remove());
    const box = map.getBoundingClientRect();
    if (!box.width) return;
    const s = svgEl('svg', { class: 'links', width: box.width, height: box.height, viewBox: `0 0 ${box.width} ${box.height}` });
    const c = (e, side) => { const r = e.getBoundingClientRect(); return [r.left - box.left + r.width / 2, side === 'top' ? r.top - box.top : r.bottom - box.top]; };
    const line = (a, b, cls, rpm) => {
      const my = (a[1] + b[1]) / 2;
      const p = svgEl('path', { d: `M${a[0]} ${a[1]} C${a[0]} ${my} ${b[0]} ${my} ${b[0]} ${b[1]}`, class: 'link ' + cls });
      const dur = rpm > 0 ? Math.max(0.6, Math.min(8, 8 / Math.log2(2 + rpm))) : 0;
      if (dur) p.style.animationDuration = dur + 's'; else p.classList.add('idle');
      s.append(p);
    };
    const net = map.querySelector('.net'), gate = map.querySelector('.gate');
    const totalRpm = [...map.querySelectorAll('.flow')].reduce((x, f) => x + Number(f.dataset.rpm || 0), 0);
    if (net && gate) line(c(net, 'bottom'), c(gate, 'top'), 'lv-ok', totalRpm);
    // 入口(Caddy)を通るもの(アクセス記録のあるサービス)だけ線を引く
    if (gate) map.querySelectorAll('.lane-group .tile').forEach((tl) => {
      if (!tl.querySelector('.flow')?.dataset.web) return;
      const lv = (tl.className.match(/lv-\w+/) || ['lv-ok'])[0];
      line(c(gate, 'bottom'), c(tl, 'top'), lv, Number(tl.querySelector('.flow')?.dataset.rpm || 0));
    });
    map.prepend(s);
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
      tb.append(el('tr', { class: lvClass(s.level), onclick: () => openDrawer(s.id) },
        el('td', { class: 'nm' }, el('span', { class: 'ico', text: s.icon || '⚙️' }), s.name),
        el('td', null, el('span', { class: 'dot' }), t(s.quarantined ? 'state.quarantined' : 'lvl.' + s.level)),
        el('td', null, p ? el('span', { class: 'resp' }, p.ok ? `${p.ms} ms` : `✕ ${p.code || p.err || ''}`, spark(p.hist, { w: 70, h: 16 })) : '–'),
        el('td', { class: 'proc' }, ...u.map((x) => el('span', { class: 'chip ' + (x.active === 'active' ? 'ok' : 'bad'), text: x.id.replace(/\.service$/, '') })),
          ...c.map((x) => el('span', { class: 'chip ' + (x.state === 'running' ? 'ok' : 'bad'), text: '🐳 ' + x.name }))),
        el('td', { text: u.length ? `${fmtN(mem)} MB` : '–' }),
        el('td', { text: u.length ? fmtN(restarts) : '–' }),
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

  function renderAccess() {
    const acc = Object.entries(data.access || {}).filter(([, a]) => a.total24h > 0).sort((x, y) => y[1].total24h - x[1].total24h);
    const box = section('sec-acc', t('sec.acc'));
    const tb = el('tbody');
    acc.forEach(([site, a]) => tb.append(el('tr', { class: a.err5xx10m >= 20 ? 'lv-warn' : '' },
      el('td', { class: 'nm', text: site }), el('td', { text: fmtN(a.total24h) }), el('td', { text: fmtN(a.visitors24h) }),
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
      el('div', null, el('h3', { text: s.name }), el('div', { class: 'tile-state' }, el('span', { class: 'dot' }), t(s.quarantined ? 'state.quarantined' : 'lvl.' + s.level))),
      el('button', { class: 'x', type: 'button', 'aria-label': t('close'), onclick: closeDrawer }, '×')));
    if (s.desc) dr.append(el('p', { class: 'sub', text: s.desc }));
    if (s.url) dr.append(el('p', null, el('a', { href: s.url, target: '_blank', rel: 'noopener', text: s.url + ' ↗' })));
    if (issues.length) dr.append(el('ul', { class: 'issues' }, ...issues.map((i) => { const h = issueHint(i);
      return el('li', { class: lvClass(i.level) }, el('span', { class: 'dot' }), el('span', { class: 'msg', text: issueText(i) }), h ? el('span', { class: 'hint' }, el('code', { text: h }), copyBtn(h)) : null); })));
    if (p) dr.append(el('h4', { text: t('respHist') }), el('p', { class: 'sub', text: p.ok ? t('respNow', { ms: p.ms, code: p.code }) : t('respFail', { code: p.code || p.err || '' }) }),
      spark(p.hist, { w: 320, h: 40 }));
    for (const u of s.units || []) dr.append(el('h4', { text: '⚙️ ' + u.id }), el('dl', null,
      el('dt', { text: t('col.state') }), el('dd', { text: `${u.active} (${u.sub})` }),
      el('dt', { text: t('activeSince') }), el('dd', { text: u.since || '–' }),
      el('dt', { text: t('col.mem') }), el('dd', { text: u.memMB !== null ? `${fmtN(u.memMB)} MB` : '–' }),
      el('dt', { text: 'CPU' }), el('dd', { text: u.cpuPct !== null && u.cpuPct !== undefined ? `${u.cpuPct}%` : '–' }),
      el('dt', { text: t('col.restarts') }), el('dd', { text: fmtN(u.restarts) })),
    el('div', { class: 'hint' }, el('code', { text: `journalctl -u ${u.id} -n 100` }), copyBtn(`journalctl -u ${u.id} -n 100`)));
    for (const c of s.containers || []) dr.append(el('h4', { text: '🐳 ' + c.name }), el('p', { class: 'sub', text: `${c.state} · ${c.status}` }),
      el('div', { class: 'hint' }, el('code', { text: `sudo docker logs --tail 100 ${c.name}` }), copyBtn(`sudo docker logs --tail 100 ${c.name}`)));
    if (a) dr.append(el('h4', { text: t('sec.acc') }), el('p', { class: 'sub', text: t('accLine', { n: fmtN(a.total24h), v: fmtN(a.visitors24h), e: fmtN(a.err5xx24h) }) }),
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
