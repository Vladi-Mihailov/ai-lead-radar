#!/usr/bin/env bash
# Daily backup of the tr-fines-vps configuration (run by tr-config-backup.timer, root).
# Contents: proxy, firewall, SSH, DNS, update and monitor configs + the monitor state DB (payment dates set by /paid,
# open incidents). NOT included: the WireGuard private key (a rebuilt box gets a new key, DE gets its public key)
# and the monitoring bot token (/etc/infra-monitor/env). Keeps 14 archives; /var/backups/tr-config/latest.tar.gz is
# what DE may pull (optional, see SETUP.md "Backups").
set -euo pipefail
OUT=/var/backups/tr-config
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
install -d -m 700 "$OUT"

copy() { [ -e "$1" ] && { mkdir -p "$WORK$(dirname "$1")"; cp -a "$1" "$WORK$1"; } || true; }
for path in /etc/tinyproxy /etc/systemd/system/tinyproxy.service.d /etc/ssh/sshd_config.d \
            /etc/systemd/resolved.conf.d /etc/apt/apt.conf.d/52unattended-security /etc/ufw/user.rules \
            /etc/ufw/user6.rules /etc/infra-monitor/monitor.toml /etc/infra-monitor/known_hosts \
            /etc/infra-probe/probe.toml /etc/systemd/system/infra-monitor.service /etc/hostname; do
  copy "$path"
done
if [ -f /etc/wireguard/wg0.conf ]; then
  mkdir -p "$WORK/etc/wireguard"
  sed -E 's/^(PrivateKey *= *).*/\1<redacted: regenerate with wg genkey>/' /etc/wireguard/wg0.conf > "$WORK/etc/wireguard/wg0.conf"
  cp -a /etc/wireguard/tr.pub "$WORK/etc/wireguard/" 2>/dev/null || true
fi
if [ -f /var/lib/infra-monitor/state.db ]; then
  mkdir -p "$WORK/var/lib/infra-monitor"
  sqlite3 /var/lib/infra-monitor/state.db ".backup '$WORK/var/lib/infra-monitor/state.db'"
fi
grep -rlE 'PrivateKey *= *[A-Za-z0-9+/]{43}=|BOT_TOKEN=' "$WORK" && { echo "secret found in the backup set, aborting" >&2; exit 1; } || true
tar -C "$WORK" -czf "$OUT/tr-config-$STAMP.tar.gz" .
chmod 600 "$OUT/tr-config-$STAMP.tar.gz"
ln -sfn "tr-config-$STAMP.tar.gz" "$OUT/latest.tar.gz"
ls -1t "$OUT"/tr-config-*.tar.gz | tail -n +15 | xargs -r rm -f
echo "backup $OUT/tr-config-$STAMP.tar.gz ($(du -h "$OUT/tr-config-$STAMP.tar.gz" | cut -f1))"
