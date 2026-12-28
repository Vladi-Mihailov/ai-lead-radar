#!/usr/bin/env bash
# Setup of tr-fines-vps (Netlen Cloud-2, Istanbul, Ubuntu 24.04). Run as root ON THE TR BOX, from a copy of
# deploy/tr-vps/ (e.g. /root/tr-vps). Every step is idempotent and backs up a file before replacing it.
#
#   TR_SSH_KEY_FP=SHA256:... (fingerprint of the order's SSH key, `ssh-keygen -lf tr_fines_vps_ed25519.pub`)
#   must be exported for check and harden: the key itself never lives in the repo.
#   TR_DE_IP=<public IPv4 of DE prod> must be exported for harden (WireGuard is allowed only from it).
#
#   bash bootstrap.sh check                      read-only preflight: OS, key, SSH port, virt + WireGuard,
#                                                TCP + TLS to KGM, DNS — everything the 48-hour refund decision needs
#   bash bootstrap.sh harden                     updates, key-only SSH, firewall, security auto-updates, DNS
#   bash bootstrap.sh egress <DE_WG_PUBLIC_KEY>  WireGuard to DE prod + tinyproxy (KGM allowlist only)
#   bash bootstrap.sh verify                     read-only: services, firewall, tunnel, DNS, proxy allowlist
#
# Nothing here touches DE or GE. The DE side (wg-tr interface, turkeybot drop-in) is a separate step with its own GO,
# see deploy/tr-vps/SETUP.md.
set -euo pipefail

DIR=$(cd "$(dirname "$0")" && pwd)
FILES="$DIR/files"
DE_IP="${TR_DE_IP:-}"              # public IPv4 of DE prod (WireGuard peer), exported by the operator: not in the repo
KEY_COMMENT="tr-fines-vps"          # comment of the order's SSH key (tr_fines_vps_ed25519, kept by the owner)
KEY_FP="${TR_SSH_KEY_FP:-}"
KGM_HOST="webihlaltakip.kgm.gov.tr"
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a

say()  { printf '== %s\n' "$*"; }
ok()   { printf 'OK   %s\n' "$*"; }
warn() { printf 'WARN %s\n' "$*"; }
die()  { printf 'FAIL %s\n' "$*" >&2; exit 1; }

need_root() { [ "$(id -u)" -eq 0 ] || die "run as root"; }

backup() {  # backup <file>: copy next to it once per run
  [ -e "$1" ] && cp -a "$1" "$1.bak-$STAMP" && echo "     backup: $1.bak-$STAMP" || true
}

install_file() {  # install_file <src> <dst> <mode>
  if [ -e "$2" ] && cmp -s "$1" "$2"; then ok "unchanged $2"; return; fi
  backup "$2"
  install -D -m "$3" -o root -g root "$1" "$2"
  ok "installed $2"
}

key_present() {
  [[ "$KEY_FP" =~ ^SHA256:[A-Za-z0-9+/]{43}$ ]] || return 1
  [ -s /root/.ssh/authorized_keys ] || return 1
  ssh-keygen -lf /root/.ssh/authorized_keys 2>/dev/null | grep -qF -- "$KEY_FP"
}

ssh_ports() {  # the port(s) sshd really listens on, from its effective config
  { sshd -T 2>/dev/null | awk '$1 == "port" {print $2}' | sort -u; } || true
}

cloudflare_dns() {  # prints the Cloudflare resolvers systemd-resolved uses on any link, if any
  { resolvectl dns 2>/dev/null | grep -oE '\b1\.(1\.1\.1|0\.0\.1)\b' | sort -u | tr '\n' ' '; } || true
}

cmd_check() {
  say "system"
  . /etc/os-release
  echo "     $PRETTY_NAME, kernel $(uname -r), hostname $(hostname), $(nproc) vCPU, $(free -m | awk '/Mem:/{print $2}') MiB RAM, disk / $(df -h / | awk 'NR==2{print $2" ("$5" used)"}')"
  [ "${VERSION_ID:-}" = "24.04" ] && ok "Ubuntu 24.04" || warn "expected Ubuntu 24.04, got ${VERSION_ID:-?}"
  [ "$(hostname)" = "tr-fines-vps" ] && ok "hostname tr-fines-vps" || warn "hostname is $(hostname) (harden sets tr-fines-vps)"
  say "public IP and reachability (TCP connects only, no HTTP requests)"
  ip -4 -o addr show scope global | awk '{print "     "$2" "$4}'
  for t in "$KGM_HOST 443" "dijital.gib.gov.tr 443"; do
    set -- $t
    timeout 6 bash -c "</dev/tcp/$1/$2" 2>/dev/null && ok "TCP $1:$2" || warn "TCP $1:$2 failed"
  done
  say "TLS to KGM (handshake + certificate check only, no HTTP request)"
  if command -v openssl >/dev/null; then
    if timeout 15 openssl s_client -connect "$KGM_HOST:443" -servername "$KGM_HOST" -verify_return_error \
         -verify_hostname "$KGM_HOST" </dev/null >/dev/null 2>&1; then
      ok "TLS $KGM_HOST: handshake and certificate OK"
    else
      warn "TLS $KGM_HOST failed (blocked after TCP, or certificate problem): KGM will not work from this IP"
    fi
  else
    warn "openssl not installed: TLS to KGM not checked"
  fi
  say "virtualization and WireGuard"
  local virt; virt=$(systemd-detect-virt 2>/dev/null) || true; virt=${virt:-unknown}
  case "$virt" in
    openvz|lxc|lxc-libvirt|systemd-nspawn|docker|podman) warn "virtualization: $virt (container): no own kernel, WireGuard needs the host's module" ;;
    *) ok "virtualization: $virt" ;;
  esac
  if modinfo wireguard >/dev/null 2>&1 || [ -d /sys/module/wireguard ]; then
    ok "kernel module wireguard available"
  else
    warn "kernel module wireguard NOT available: the tunnel to DE cannot be built on this server"
  fi
  say "SSH key login"
  if [ -z "$KEY_FP" ]; then
    warn "TR_SSH_KEY_FP is not set: export the order key's fingerprint (ssh-keygen -lf tr_fines_vps_ed25519.pub)"
  elif key_present; then
    ok "authorized_keys has the $KEY_COMMENT key ($KEY_FP)"
  else
    warn "the key $KEY_FP is NOT in /root/.ssh/authorized_keys: harden will refuse to disable passwords"
  fi
  local ports; ports=$(ssh_ports | tr '\n' ' ')
  [ "$ports" = "22 " ] && ok "sshd listens on port 22" || warn "sshd port(s): ${ports:-unknown}; harden opens exactly these in ufw"
  sshd -T 2>/dev/null | grep -E '^(passwordauthentication|permitrootlogin|kbdinteractiveauthentication) ' | sed 's/^/     sshd: /'
  say "packages / services"
  for p in wireguard-tools tinyproxy ufw unattended-upgrades bind9-dnsutils openssl; do
    dpkg -s "$p" >/dev/null 2>&1 && ok "package $p installed" || echo "     package $p: will be installed"
  done
  ufw status 2>/dev/null | head -3 | sed 's/^/     /' || true
  say "DNS"
  resolvectl dns 2>/dev/null | sed 's/^/     /' || true
  local cf; cf=$(cloudflare_dns); cf=${cf% }
  [ -z "$cf" ] && ok "no Cloudflare resolver in use" || warn "Cloudflare resolver in use ($cf): harden configures Quad9 + Google globally"
  [ -f /var/run/reboot-required ] && warn "reboot required (pending updates)" || ok "no reboot required"
}

cmd_harden() {
  need_root
  [ -n "$KEY_FP" ] || die "export TR_SSH_KEY_FP=<fingerprint of the order's SSH key> first (ssh-keygen -lf tr_fines_vps_ed25519.pub)"
  printf '%s' "$DE_IP" | grep -qE '^[0-9]{1,3}(\.[0-9]{1,3}){3}$' || die "export TR_DE_IP=<public IPv4 of DE prod> first (WireGuard is allowed only from it)"
  key_present || die "the key $KEY_FP is not in /root/.ssh/authorized_keys — refusing to disable password login"
  local ports; ports=$(ssh_ports)
  [ -n "$ports" ] || die "cannot read the sshd port (sshd -T failed) — refusing to enable the firewall"
  say "hostname"
  [ "$(hostname)" = "tr-fines-vps" ] || { hostnamectl set-hostname tr-fines-vps; ok "hostname set to tr-fines-vps"; }
  say "packages (apt update + full upgrade; no reboot here)"
  apt-get update -q
  apt-get -y -q -o Dpkg::Options::=--force-confold full-upgrade
  apt-get -y -q install --no-install-recommends ufw unattended-upgrades bind9-dnsutils openssl wireguard-tools python3 sqlite3
  say "SSH: key only"
  local sshd_dropin=/etc/ssh/sshd_config.d/10-hardening.conf
  install_file "$FILES/sshd-10-hardening.conf" "$sshd_dropin" 0644
  if ! sshd -t; then
    # never leave a drop-in that would stop sshd from starting at the next reboot
    local prev; prev=$(ls -1t "$sshd_dropin".bak-* 2>/dev/null | head -1 || true)
    if [ -n "$prev" ]; then cp -a "$prev" "$sshd_dropin"; else rm -f "$sshd_dropin"; fi
    sshd -t && die "sshd rejected the new drop-in; it was rolled back, the running config is unchanged" \
            || die "sshd config test fails even after the rollback: inspect /etc/ssh/sshd_config.d before any reboot"
  fi
  systemctl reload ssh.service 2>/dev/null || systemctl reload sshd.service 2>/dev/null || systemctl restart ssh.socket
  ok "sshd reloaded (current sessions stay open; test a NEW key login before closing this one)"
  say "security auto-updates (no automatic reboot)"
  install_file "$FILES/52unattended-security.conf" /etc/apt/apt.conf.d/52unattended-security 0644
  systemctl enable --now unattended-upgrades.service >/dev/null
  say "DNS (Quad9 + Google, not Cloudflare)"
  install_file "$FILES/resolved-10-dns.conf" /etc/systemd/resolved.conf.d/10-dns.conf 0644
  systemctl restart systemd-resolved
  getent hosts webihlaltakip.kgm.gov.tr >/dev/null && ok "kgm.gov.tr resolves: $(getent hosts webihlaltakip.kgm.gov.tr | awk '{print $1}')" || warn "kgm.gov.tr does not resolve yet"
  say "firewall: deny incoming except SSH (rate-limited) and WireGuard from DE prod"
  ufw --force default deny incoming >/dev/null
  ufw --force default allow outgoing >/dev/null
  local port
  for port in $ports; do
    ufw limit "$port/tcp" comment 'SSH (key only)' >/dev/null
    ok "ufw: SSH port $port/tcp (limit)"
  done
  ufw allow from "$DE_IP" to any port 51820 proto udp comment 'WireGuard from DE prod' >/dev/null
  ufw --force enable >/dev/null
  ufw status verbose | sed 's/^/     /'
  [ -f /var/run/reboot-required ] && warn "a reboot is required by the upgrade: agree a window with the owner" || ok "no reboot required"
}

cmd_egress() {
  need_root
  local de_pub="${1:-}"
  [[ "$de_pub" =~ ^[A-Za-z0-9+/]{43}=$ ]] || die "usage: bootstrap.sh egress <DE_WG_PUBLIC_KEY> (44-char base64 from 'wg pubkey' on DE)"
  apt-get -y -q install --no-install-recommends wireguard-tools tinyproxy
  say "WireGuard wg0 10.60.0.2/30 (peer: DE prod 10.60.0.1 only)"
  umask 077
  install -d -m 700 /etc/wireguard
  if [ ! -s /etc/wireguard/tr.key ]; then wg genkey > /etc/wireguard/tr.key; ok "generated /etc/wireguard/tr.key (stays on this box)"; fi
  wg pubkey < /etc/wireguard/tr.key > /etc/wireguard/tr.pub
  local tmp; tmp=$(mktemp)
  sed -e "s#__TR_PRIVATE_KEY__#$(cat /etc/wireguard/tr.key)#" -e "s#__DE_PUBLIC_KEY__#$de_pub#" "$FILES/wg0.conf.template" > "$tmp"
  install_file "$tmp" /etc/wireguard/wg0.conf 0600; rm -f "$tmp"
  systemctl enable wg-quick@wg0.service >/dev/null
  systemctl restart wg-quick@wg0.service
  ok "wg0 up; TR public key for DE (put it into DE wg-tr.conf): $(cat /etc/wireguard/tr.pub)"
  say "tinyproxy: CONNECT :443 to the allowlist only, listening on 10.60.0.2 for 10.60.0.1"
  install_file "$FILES/tinyproxy.conf" /etc/tinyproxy/tinyproxy.conf 0644
  install_file "$FILES/allowlist.filter" /etc/tinyproxy/allowlist.filter 0644
  install_file "$FILES/tinyproxy-override.conf" /etc/systemd/system/tinyproxy.service.d/override.conf 0644
  systemctl daemon-reload
  systemctl enable tinyproxy.service >/dev/null
  systemctl restart tinyproxy.service
  ufw allow in on wg0 from 10.60.0.1 to 10.60.0.2 port 3128 proto tcp comment 'KGM egress proxy for DE prod' >/dev/null
  ok "firewall: 3128/tcp only on wg0 from 10.60.0.1"
  cmd_verify
}

cmd_verify() {
  say "services"
  for u in ssh.socket wg-quick@wg0 tinyproxy unattended-upgrades ufw; do
    printf '     %-22s %s\n' "$u" "$(systemctl is-active "$u" 2>/dev/null || true)"
  done
  say "listening sockets (expect 22 and 51820/udp public, 3128 only on 10.60.0.2)"
  ss -lntup 2>/dev/null | awk 'NR>1{print "     "$1" "$5}' | sort -u
  if ss -lnt 2>/dev/null | awk '{print $4}' | grep -qE '^(0\.0\.0\.0|\*|\[::\]):3128$'; then die "tinyproxy listens on all interfaces"; fi
  say "tunnel"
  wg show wg0 2>/dev/null | sed -n '1,12p' | sed 's/^/     /' || warn "wg0 is not up"
  say "DNS seen by the proxy (this box's resolver)"
  echo "     kgm: $(getent hosts $KGM_HOST | awk '{print $1}' || echo UNRESOLVABLE); public quad9: $(dig +short +time=5 +tries=1 @9.9.9.9 $KGM_HOST A | head -1)"
  local cf; cf=$(cloudflare_dns); cf=${cf% }
  [ -z "$cf" ] && ok "no Cloudflare resolver in use" || warn "Cloudflare resolver still in use on a link ($cf): resolved takes the first good answer, but check 'resolvectl status'"
  say "proxy configuration"
  grep -E '^(Listen|Port|Allow|ConnectPort|FilterDefaultDeny|FilterType|Filter) ' /etc/tinyproxy/tinyproxy.conf 2>/dev/null | sed 's/^/     /' || warn "no tinyproxy.conf"
  echo "     allowlist: $(tr '\n' ' ' < /etc/tinyproxy/allowlist.filter 2>/dev/null)"
  echo "     The proxy accepts only 10.60.0.1, so the end-to-end test runs FROM DE prod:"
  echo "     python -m reader.turkey_bot.kgm.route --through-proxy (CONNECT + verified TLS to KGM, example.com must be refused)"
  [ -f /var/run/reboot-required ] && warn "reboot required" || ok "no reboot required"
}

case "${1:-}" in
  check) cmd_check ;;
  harden) cmd_harden ;;
  egress) shift; cmd_egress "${1:-}" ;;
  verify) cmd_verify ;;
  *) sed -n '2,12p' "$0"; exit 1 ;;
esac
