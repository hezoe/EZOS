#!/bin/bash
# EZOS ダッシュボードの値を集める係のインストーラ(要 root)。EZOS/ops/dashboard の正本を system パスへ設置して有効化する。
set -eu
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ "$(id -u)" -eq 0 ] || { echo "root で実行してください: sudo $0" >&2; exit 1; }
install -m 0755 "$SRC/ezos-dashboard-collector.py" /usr/local/sbin/ezos-dashboard-collector.py
install -m 0644 "$SRC/ezos-dashboard.service" /etc/systemd/system/ezos-dashboard.service
sed -i "s|^Documentation=file:.*|Documentation=file:$SRC/README.md|" /etc/systemd/system/ezos-dashboard.service
if [ ! -e /etc/ezos-dashboard.json ]; then
  install -m 0640 -o root -g "${EZDASH_GROUP:-debian}" "$SRC/ezos-dashboard.json.example" /etc/ezos-dashboard.json
  echo "/etc/ezos-dashboard.json を例から作りました。サービスの名前・URL などを書き換えてください。"
fi
systemctl daemon-reload
systemctl enable --now ezos-dashboard.service
systemctl restart ezos-dashboard.service
sleep 7
if [ -s /run/ezos-dashboard/status.json ]; then echo "OK: /run/ezos-dashboard/status.json を書いています"; else echo "まだ出力がありません: journalctl -u ezos-dashboard -n 50" >&2; fi
