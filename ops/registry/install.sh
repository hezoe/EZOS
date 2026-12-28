#!/bin/bash
# EZOS 台帳(registry)のインストーラ(要 root)。EZOS/ops/registry の正本を system パスへ設置する。
# 今の手書き(ダッシュボードの services・watchdog の SERVICES/CERT_HOSTS・secguard の TARGETS)を台帳へ移す移行は
# 設置と別に、README の手順(migrate → 確認 → 切り替え)で行う。--enable を付けたときだけ timer を有効にする。
set -eu
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ "$(id -u)" -eq 0 ] || { echo "root で実行してください: sudo $0" >&2; exit 1; }
python3 -I -m py_compile "$SRC/ezos-registry.py"
install -m 0755 "$SRC/ezos-registry.py" /usr/local/sbin/ezos-registry.py
ln -sfn /usr/local/sbin/ezos-registry.py /usr/local/sbin/ezos-registry
install -m 0644 "$SRC/ezos-registry.service" /etc/systemd/system/ezos-registry.service
install -m 0644 "$SRC/ezos-registry.timer" /etc/systemd/system/ezos-registry.timer
sed -i "s|^Documentation=file:.*|Documentation=file:$SRC/README.md|" /etc/systemd/system/ezos-registry.service
install -d -m 0750 -o root -g "${EZREG_GROUP:-debian}" /etc/ezos-registry.d
chmod 0640 /etc/ezos-registry.d/*.json 2>/dev/null || true
install -d -m 0755 /var/lib/ezos-registry
systemctl daemon-reload
if [ "${1:-}" = "--enable" ]; then
  systemctl enable --now ezos-registry.timer
  echo "有効化: ezos-registry.timer(5 分ごとに scan)"
else
  echo "設置のみ。移行のあと: sudo $0 --enable"
fi
