#!/bin/bash
# remote-host-watch: 別ホスト(例: JP1)を EZOS の VPS から見張る(2026-11-19)。
#   - VPN(WireGuard)のつながり・SSH で届くか
#   - 相手の入口(authorized_keys の command= で「状態を出す/決めたユニットを再起動する」だけに絞った鍵)で
#     サービス・failed ユニット・ディスク・メモリ・相手側の DB バックアップの鮮度
#   - 公開 URL の L7(HTTP ステータス・本文)
#   - 相手が受け取っているデータの新しさ(REMOTE_FEEDS・入口の「feed <名前> <最後の受信 秒前> …」の行。2026-12-04)
#     注意(warn 秒以上)はふだんの宛先、異常(crit 秒以上)は至急の宛先へ。入口の出力は $STATE_DIR/<名前>-status.txt に残す
#     (ダッシュボードが読む。集計値だけで秘密は入らない)
# 連続 FAIL_THRESHOLD 回の異常で ntfy に 1 回知らせ、ユニット/URL に対応するユニットは相手の入口で再起動する
# (同じユニットは相手側で 15 分に 1 回まで)。異常が続けば REMIND_SEC ごとに念押し、戻れば回復を知らせる。
# 設置: /usr/local/bin/remote-host-watch.sh (root) / 設定: /etc/remote-host-watch.conf(実値・非公開)
set -u

CONF="${1:-/etc/remote-host-watch.conf}"
# shellcheck source=/dev/null
[ -r "$CONF" ] && . "$CONF" || { echo "conf読込失敗: $CONF" >&2; exit 1; }
# 通知先は service-watchdog と同じ
# shellcheck source=/dev/null
[ -z "${NTFY_TOPIC:-}" ] && [ -r /etc/service-watchdog.conf ] && . <(grep -E '^NTFY_(URL|TOPIC)=' /etc/service-watchdog.conf)
[ -z "${NTFY_TOPIC_URGENT:-}" ] && [ -r /etc/service-watchdog.conf ] && . <(grep -E '^NTFY_TOPIC_URGENT=' /etc/service-watchdog.conf)
: "${NTFY_URL:=https://ntfy.sh}"; : "${NTFY_TOPIC:?}"
: "${STATE_DIR:=/var/lib/remote-host-watch}"; : "${FAIL_THRESHOLD:=3}"; : "${REMIND_SEC:=21600}"
: "${CURL_TIMEOUT:=10}"; : "${WG_STALE_SEC:=180}"
: "${DISK_WARN_PCT:=90}"; : "${MEM_AVAIL_WARN_MB:=200}"; : "${BACKUP_MAX_AGE_SEC:=93600}"
[ -n "${REMOTE_FEEDS+x}" ] || REMOTE_FEEDS=()
mkdir -p "$STATE_DIR"; chmod 700 "$STATE_DIR"
now() { date +%s; }
stamp() { date '+%F %T %Z'; }
log() { echo "[$(stamp)] $*"; }

# 2026-12-03: 至急(priority high/urgent)は NTFY_TOPIC_URGENT へ。ふだんのお知らせに埋もれて隔離に 24 時間気づかなかったため
# (2026-12-02 flightlog)。NTFY_TOPIC_URGENT が無ければ従来どおり NTFY_TOPIC。
ntfy_topic() { case "$1" in high|urgent|max|4|5) echo "${NTFY_TOPIC_URGENT:-$NTFY_TOPIC}" ;; *) echo "$NTFY_TOPIC" ;; esac; }
notify() {
  local title="$1" body="$2" prio="${3:-default}" tags="${4:-warning}"
  curl -s -m 8 -H "Title: $title" -H "Priority: $prio" -H "Tags: $tags" \
    --data-binary "$body" "$NTFY_URL/$(ntfy_topic "$prio")" >/dev/null 2>&1
}

# agent <user@host> <鍵> <コマンド...>: 相手の入口を呼ぶ
agent() {
  local dest="$1" key="$2"; shift 2
  timeout 30 ssh -i "$key" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=15 \
    -o UserKnownHostsFile=/home/debian/.ssh/known_hosts "$dest" "$*" </dev/null 2>/dev/null
}

# item <名前> <キー> <異常 0/1> <何が> <詳細> [再起動するユニット] [通知の重さ(既定 high)]
item() {
  local hn="$1" key="$1-$2" bad="$3" what="$4" det="$5" unit="${6:-}" prio="${7:-high}"
  local cf="$STATE_DIR/$key.count" af="$STATE_DIR/$key.alert" c last
  if [ "$bad" = 0 ]; then
    echo 0 > "$cf"
    if [ -e "$af" ]; then
      rm -f "$af"; log "RECOVERED $key ($det)"
      notify "remote-watch: $hn $2 OK" "✅ $hn: $what が回復しました。($det)
$(stamp)" default white_check_mark
    fi
    return
  fi
  c=$(( $(cat "$cf" 2>/dev/null || echo 0) + 1 )); echo "$c" > "$cf"
  log "FAIL $key ($det) 連続$c/$FAIL_THRESHOLD"
  [ "$c" -ge "$FAIL_THRESHOLD" ] || return
  if [ -e "$af" ]; then
    last=$(cat "$af" 2>/dev/null || echo 0)
    [ $(( $(now) - last )) -ge "$REMIND_SEC" ] || return
    now > "$af"
    notify "remote-watch: $hn $2 still DOWN" "🔴 $hn: $what がまだ異常です。($det)
$(stamp)" "$prio" rotating_light
    return
  fi
  local extra=""
  if [ -n "$unit" ] && [ "$REACH" = 1 ]; then
    extra="
自動で $unit を再起動しました: $(agent "$DEST" "$KEY" restart "$unit" | head -1)"
    log "ACTION $key restart $unit"
  fi
  now > "$af"
  notify "remote-watch: $hn $2 DOWN" "$([ "$prio" = high ] && echo 🔴 || echo 🟡) $hn: $what が異常です($FAIL_THRESHOLD 回連続)。($det)$extra
$(stamp)" "$prio" "$([ "$prio" = high ] && echo rotating_light || echo warning)"
}

wg_age() {   # wg_age <IF> <公開鍵>: 最後のハンドシェイクからの秒数(-1=なし)
  local t; t=$(wg show "$1" latest-handshakes 2>/dev/null | awk -v k="$2" '$1 == k { print $2 }')
  [ -n "$t" ] && [ "$t" != 0 ] && echo $(( $(now) - t )) || echo -1
}

for rec in "${REMOTE_HOSTS[@]}"; do
  IFS='|' read -r HN DEST KEY WGIF WGPUB RESTARTABLE <<< "$rec"
  age=$(wg_age "$WGIF" "$WGPUB")
  wgdet="VPN の最後の通信 ${age}秒前"; [ "$age" -lt 0 ] && wgdet="VPN の通信なし"
  wgbad=0; { [ "$age" -lt 0 ] || [ "$age" -gt "$WG_STALE_SEC" ]; } && wgbad=1
  item "$HN" vpn "$wgbad" "VPN のつながり" "$wgdet"

  st=$(agent "$DEST" "$KEY" status); REACH=0
  grep -q '^uptime ' <<< "$st" && REACH=1
  [ "$REACH" = 1 ] && { umask 077; printf '%s\n' "$st" > "$STATE_DIR/$HN-status.txt.tmp" && mv -f "$STATE_DIR/$HN-status.txt.tmp" "$STATE_DIR/$HN-status.txt"; }
  item "$HN" ssh $(( 1 - REACH )) "SSH(監視の入口)" "$wgdet"

  if [ "$REACH" = 1 ]; then
    while read -r _ u s; do
      r=""; case " $RESTARTABLE " in *" $u "*) r="$u" ;; esac
      item "$HN" "unit-$u" "$([ "$s" = active ] && echo 0 || echo 1)" "サービス $u" "is-active=$s" "$r"
    done < <(grep '^unit ' <<< "$st")
    f=$(awk '/^failed / { $1=""; sub(/^ /,""); print }' <<< "$st")
    item "$HN" failed "$([ "$f" = - ] && echo 0 || echo 1)" "systemd の failed ユニット" "${f}"
    while read -r _ m p; do
      item "$HN" "disk$(tr '/' '_' <<< "$m")" "$([ "$p" -ge "$DISK_WARN_PCT" ] && echo 1 || echo 0)" "ディスク $m" "使用 ${p}%"
    done < <(grep '^disk ' <<< "$st")
    read -r _ ma sw < <(grep '^mem ' <<< "$st")
    item "$HN" mem "$([ "${ma:-9999}" -lt "$MEM_AVAIL_WARN_MB" ] && echo 1 || echo 0)" "空きメモリ" "空き ${ma}MB・スワップ ${sw}%"
    if grep -q '^backup_age ' <<< "$st"; then   # 入口が backup_age を出すホストだけ判定(il6www3 は DB なしのため出さない)
    ba=$(awk '/^backup_age / { print $2 }' <<< "$st")
    item "$HN" backup "$({ [ "${ba:--1}" -lt 0 ] || [ "$ba" -ge "$BACKUP_MAX_AGE_SEC" ]; } && echo 1 || echo 0)" \
      "相手側の DB バックアップ" "$([ "${ba:--1}" -lt 0 ] && echo なし || echo "最新は約$(( ba / 3600 ))時間前")"
    fi
    # 再起動待ちの更新は異常ではないので、出たときに 1 回だけ知らせる
    rf="$STATE_DIR/$HN-reboot.notified"
    if grep -q '^reboot_required 1' <<< "$st"; then
      [ -e "$rf" ] || { : > "$rf"; notify "remote-watch: $HN reboot pending" "ℹ $HN: 再起動を待っている更新があります(カーネル等)。都合のよい時間に再起動してください。
$(stamp)" low information_source; }
    else rm -f "$rf"; fi
    # 受け取っているデータの新しさ: REMOTE_FEEDS の "名前|feed 名|何の受信か|注意の秒|異常の秒"
    for fr in "${REMOTE_FEEDS[@]}"; do
      IFS='|' read -r fh fname flabel fwarn fcrit <<< "$fr"
      [ "$fh" = "$HN" ] || continue
      read -r _ _ fage fhb fn24 fdev fdevall _ < <(grep "^feed $fname " <<< "$st")
      # -1=まだ一度も受けていない・-2=相手の DB を読めなかった(DB の停止は unit/healthz の見張りが知らせる)→判定しない
      [ -n "${fage:-}" ] && [ "$fage" -ge 0 ] 2>/dev/null || continue
      fdet="最後の受信 $(( fage / 3600 ))時間$(( fage % 3600 / 60 ))分前・24時間 ${fn24:-?} 件・動いた端末 ${fdev:-?}/${fdevall:-?}$([ "${fhb:--1}" -ge 0 ] 2>/dev/null && echo "・最後の Heartbeat $(( fhb / 3600 ))時間前")"
      item "$HN" "feed-$fname-warn" "$([ "$fage" -ge "$fwarn" ] && echo 1 || echo 0)" "$flabel(しばらく届いていない)" "$fdet" "" default
      item "$HN" "feed-$fname" "$([ "$fage" -ge "$fcrit" ] && echo 1 || echo 0)" "$flabel(送り込みが止まった疑い)" "$fdet" "" high
    done
  fi
done

# 公開 URL の L7: "名前|キー|URL|最小|最大|本文に含む文字(空=見ない)|異常時に再起動するユニット"
for rec in "${REMOTE_HTTP[@]}"; do
  IFS='|' read -r HN k url smin smax sub unit <<< "$rec"
  for h in "${REMOTE_HOSTS[@]}"; do
    [ "${h%%|*}" = "$HN" ] && IFS='|' read -r _ DEST KEY _ _ _ <<< "$h"
  done
  REACH=0; [ "$(cat "$STATE_DIR/$HN-ssh.count" 2>/dev/null || echo 1)" = 0 ] && REACH=1
  bf=$(mktemp); code=$(curl -s -o "$bf" -m "$CURL_TIMEOUT" -w '%{http_code}' "$url" 2>/dev/null); code=$((10#${code:-0}))
  ok=1; [ "$code" -ge "$smin" ] && [ "$code" -le "$smax" ] || ok=0
  [ -n "$sub" ] && ! grep -qF -- "$sub" "$bf" && ok=0
  rm -f "$bf"
  item "$HN" "http-$k" $(( 1 - ok )) "$url" "status=$code" "$unit"
done
exit 0
