#!/usr/bin/env bash
# kgm-hosts-pin: a temporary /etc/hosts pin for webihlaltakip.kgm.gov.tr on the
# Georgian relay host (kgm-relay.service). See deploy/ge-kgm-pin/README.md.
#
# Why: since 2026-12-21 Cloudflare (1.1.1.1 / 1.0.0.1) answers SERVFAIL with
# "EDE 22: No Reachable Authority" for kgm.gov.tr names, and the relay host uses
# only Cloudflare. Google, Quad9, OpenDNS, AdGuard and both authoritative KGM
# servers answer the same A record. The pin touches only this one name: every
# other name keeps resolving through the normal resolver, and TLS is still
# verified against the hostname (the pin changes where we connect, not whom we
# trust).
#
# Modes:
#   precheck  read-only: everything apply would check, changes nothing
#   apply     check, back up /etc/hosts, add the pin, verify it from the
#             service's own environment; any failed step removes the pin again
#   verify    read-only, human-readable state of the pin
#   check     read-only, one status line for a timer/monitor
#             exit 0 = OK, 1 = WARNING, 2 = CRITICAL
#   rollback  back up /etc/hosts, remove the pin line(s)
#
# Exit codes of apply: 0 pinned (or nothing to do), 3 public DNS gives no single
# agreed address, 4 the authoritative servers disagree, 5 TLS to the address
# fails, 6 the pin did not take effect (rolled back), 7 not root.
set -uo pipefail

HOST="${KGM_PIN_HOST:-webihlaltakip.kgm.gov.tr}"
ZONE="${KGM_PIN_ZONE:-kgm.gov.tr}"
MARK="# kgm-hosts-pin"
HOSTS_FILE="${KGM_PIN_HOSTS_FILE:-/etc/hosts}"
BACKUP_DIR="${KGM_PIN_BACKUP_DIR:-/var/backups/kgm-hosts-pin}"
STATE_DIR="${KGM_PIN_STATE_DIR:-/var/lib/kgm-hosts-pin}"
SERVICE="${KGM_PIN_SERVICE:-kgm-relay}"
SERVICE_PY="${KGM_PIN_SERVICE_PYTHON:-/opt/kgm-relay/.venv/bin/python}"
# Independent public resolvers of four different operators (Google, Quad9,
# OpenDNS, AdGuard). Cloudflare is deliberately not among them: it is the one
# that fails, and it is checked separately as "upstream".
PUBLIC_RESOLVERS="${KGM_PIN_PUBLIC_RESOLVERS:-8.8.8.8 9.9.9.9 208.67.222.222 94.140.14.14}"
MIN_AGREE="${KGM_PIN_MIN_AGREE:-3}"
TIMEOUT_TLS="${KGM_PIN_TLS_TIMEOUT:-25}"

IPV4_RE='^[0-9]{1,3}(\.[0-9]{1,3}){3}$'

say() { printf '%s\n' "$*"; }
ts() { date -u +%Y%m%dT%H%M%SZ; }

# Sorted, space-separated A records of $HOST from resolver $1 ("" on failure).
resolve_at() {
  dig +short +time=5 +tries=2 @"$1" "$HOST" A 2>/dev/null | grep -E "$IPV4_RE" | sort -u | tr '\n' ' ' | sed 's/ $//'
}

# Prints "<address> <agree> <asked>" when at least MIN_AGREE public resolvers
# give exactly the same single address; prints nothing and fails otherwise.
consensus() {
  local r ans answers="" asked=0
  for r in $PUBLIC_RESOLVERS; do
    asked=$((asked + 1))
    ans=$(resolve_at "$r")
    [ -n "$ans" ] && answers+="$ans"$'\n'
  done
  local top count
  top=$(printf '%s' "$answers" | sed '/^$/d' | sort | uniq -c | sort -rn | head -1)
  [ -n "$top" ] || return 1
  count=$(printf '%s' "$top" | awk '{print $1}')
  top=$(printf '%s' "$top" | sed -E 's/^ *[0-9]+ //')
  case "$top" in *" "*) return 1 ;; esac          # several A records: a human decides
  printf '%s' "$top" | grep -qE "$IPV4_RE" || return 1
  [ "$count" -ge "$MIN_AGREE" ] || return 1
  printf '%s %s %s\n' "$top" "$count" "$asked"
}

# Answers of the authoritative servers of $ZONE, one "ns=address" per line.
authoritative() {
  local ns ip ans
  for ns in $(dig +short +time=5 +tries=2 @8.8.8.8 "$ZONE" NS 2>/dev/null | sort -u); do
    ip=$(dig +short +time=5 +tries=2 @8.8.8.8 "$ns" A 2>/dev/null | grep -E "$IPV4_RE" | head -1)
    [ -n "$ip" ] || { say "$ns=unresolved"; continue; }
    ans=$(dig +short +norec +time=5 +tries=2 @"$ip" "$HOST" A 2>/dev/null | grep -E "$IPV4_RE" | sort -u | tr '\n' ' ' | sed 's/ $//')
    say "$ns=${ans:-no-answer}"
  done
}

# TLS to address $1 with SNI and hostname verification against the system CA store.
tls_ok() {
  local out
  out=$(timeout "$TIMEOUT_TLS" openssl s_client -connect "$1:443" -servername "$HOST" \
        -verify_hostname "$HOST" -verify_return_error -brief </dev/null 2>&1) || return 1
  printf '%s\n' "$out" | grep -q 'Verification: OK'
}

tls_details() {
  timeout "$TIMEOUT_TLS" openssl s_client -connect "$1:443" -servername "$HOST" </dev/null 2>/dev/null \
    | openssl x509 -noout -subject -issuer -enddate -ext subjectAltName 2>/dev/null | sed 's/^/    /'
}

pin_lines() { grep -nF "$MARK" "$HOSTS_FILE" 2>/dev/null || true; }
pinned_ip() { grep -F "$MARK" "$HOSTS_FILE" 2>/dev/null | awk '{print $1}' | head -1; }

# What the system resolver path (nsswitch: files, then DNS) gives right now.
system_ip() { getent ahostsv4 "$HOST" 2>/dev/null | awk '{print $1}' | sort -u | tr '\n' ' ' | sed 's/ $//'; }

# The resolvers systemd-resolved really forwards to (the hosts file is not
# consulted by a direct query), "ok" if any of them answers the address $1.
upstream_state() {
  local servers s ans
  servers=$(resolvectl dns 2>/dev/null | grep -oE '[0-9]{1,3}(\.[0-9]{1,3}){3}' | sort -u)
  [ -n "$servers" ] || { say "unknown"; return; }
  for s in $servers; do
    ans=$(resolve_at "$s")
    if [ -n "$ans" ] && [ "$ans" = "$1" ]; then say "ok($s)"; return; fi
  done
  say "failing($(printf '%s' "$servers" | tr '\n' ',' | sed 's/,$//'))"
}

# Name resolution (and, with "tls", a verified TLS handshake through certifi,
# the CA store httpx uses) from the running service: its mount namespace, its
# user, its Python. No HTTP request is sent.
read -r -d '' SERVICE_SNIPPET <<'PY'
import socket, ssl, sys
host = sys.argv[1]
ips = sorted({a[4][0] for a in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)})
print("getaddrinfo=" + ",".join(ips))
if len(sys.argv) > 2 and sys.argv[2] == "tls":
    import certifi
    ctx = ssl.create_default_context(cafile=certifi.where())
    with socket.create_connection((host, 443), timeout=15) as raw:
        with ctx.wrap_socket(raw, server_hostname=host) as tls:
            print("tls=" + str(tls.version()) + " peer=" + tls.getpeername()[0])
PY

service_view() {
  local pid user group
  pid=$(systemctl show "$SERVICE" -p MainPID --value 2>/dev/null)
  if [ -z "$pid" ] || [ "$pid" = 0 ]; then say "service-not-running"; return 1; fi
  user=$(systemctl show "$SERVICE" -p User --value 2>/dev/null)
  group=$(systemctl show "$SERVICE" -p Group --value 2>/dev/null)
  nsenter -t "$pid" -m --wd=/ -- setpriv --reuid="${user:-nobody}" --regid="${group:-${user:-nogroup}}" --clear-groups \
    "$SERVICE_PY" -I -c "$SERVICE_SNIPPET" "$HOST" "$@" 2>&1 | tail -3
}

need_root() {
  [ -n "${KGM_PIN_SKIP_ROOT_CHECK:-}" ] && return 0
  [ "$(id -u)" = 0 ] || { say "kgm-hosts-pin: run as root"; exit 7; }
}

backup_hosts() {
  local tag="$1" dst
  mkdir -p "$BACKUP_DIR" && chmod 0700 "$BACKUP_DIR"
  dst="$BACKUP_DIR/hosts.$tag.$(ts)"
  cp -a "$HOSTS_FILE" "$dst" || { say "ABORT: backup of $HOSTS_FILE failed"; exit 1; }
  say "$dst"
}

# Rewrite the hosts file in place (same inode, owner and mode) without the pin.
remove_pin_lines() {
  local tmp
  tmp=$(mktemp) || return 1
  grep -vF "$MARK" "$HOSTS_FILE" >"$tmp"
  cat "$tmp" >"$HOSTS_FILE"
  rm -f "$tmp"
}

# Shared checks of precheck/apply. Sets CONS_IP, CONS_TXT. Returns the apply exit code.
run_checks() {
  local c auth bad
  say "== public resolvers ($PUBLIC_RESOLVERS):"
  for r in $PUBLIC_RESOLVERS; do say "    $r -> [$(resolve_at "$r")]"; done
  if ! c=$(consensus); then
    say "FAIL: fewer than $MIN_AGREE public resolvers agree on one address"
    return 3
  fi
  CONS_IP=${c%% *}
  CONS_TXT="$(printf '%s' "$c" | awk '{print $2"/"$3}') agree"
  say "    consensus: $CONS_IP ($CONS_TXT)"
  say "== authoritative servers of $ZONE:"
  auth=$(authoritative)
  printf '%s\n' "$auth" | sed 's/^/    /'
  bad=$(printf '%s\n' "$auth" | grep -E '=[0-9]' | grep -vE "=$CONS_IP\$" || true)
  if [ -n "$bad" ]; then
    say "FAIL: an authoritative server answers something else: $bad"
    return 4
  fi
  say "== TLS to $CONS_IP (SNI $HOST, hostname verification on):"
  if ! tls_ok "$CONS_IP"; then
    say "FAIL: TLS to $CONS_IP does not verify for $HOST"
    return 5
  fi
  say "    Verification: OK"
  tls_details "$CONS_IP"
  return 0
}

mode_precheck() {
  local rc
  run_checks; rc=$?
  say "== system resolver now: [$(system_ip)]  upstream: $(upstream_state "${CONS_IP:-none}")"
  say "== pin lines now:"; pin_lines | sed 's/^/    /'
  [ "$rc" = 0 ] && say "PRECHECK OK: apply would pin $HOST -> $CONS_IP" || say "PRECHECK FAILED (code $rc): apply would change nothing"
  return "$rc"
}

mode_apply() {
  need_root
  local rc sys bk view
  if [ -n "$(pin_lines)" ]; then
    say "already pinned:"; pin_lines | sed 's/^/    /'
    mode_verify
    return $?
  fi
  run_checks; rc=$?
  [ "$rc" = 0 ] || { say "ABORT (code $rc): nothing changed"; return "$rc"; }
  sys=$(system_ip)
  if [ "$sys" = "$CONS_IP" ] && [ -z "${KGM_PIN_FORCE:-}" ]; then
    say "NOT NEEDED: the system resolver already gives $CONS_IP; nothing changed"
    return 0
  fi
  say "== system resolver before: [${sys:-fails}]"
  bk=$(backup_hosts pre-pin) || exit 1
  say "== backup: $bk"
  # A last line without a newline would swallow the pin into it.
  [ -z "$(tail -c1 "$HOSTS_FILE")" ] || printf '\n' >>"$HOSTS_FILE"
  printf '%s %s  %s %s; Cloudflare SERVFAIL EDE 22 since 2026-12-21; remove: kgm-hosts-pin rollback\n' \
    "$CONS_IP" "$HOST" "$MARK" "$(date -u +%F)" >>"$HOSTS_FILE"
  say "== added: $(pin_lines)"
  sys=$(system_ip)
  view=$(service_view tls)
  say "== system resolver after: [$sys]"
  say "== from $SERVICE (its mount namespace, user and Python):"
  printf '%s\n' "$view" | sed 's/^/    /'
  if [ "$sys" = "$CONS_IP" ] \
     && printf '%s\n' "$view" | grep -qx "getaddrinfo=$CONS_IP" \
     && printf '%s\n' "$view" | grep -q "^tls=.* peer=$CONS_IP\$"; then
    say "PINNED: $HOST -> $CONS_IP (TLS verified from the service environment)"
    return 0
  fi
  say "FAIL: the pin did not take effect in the service environment; rolling back"
  remove_pin_lines
  if cmp -s "$HOSTS_FILE" "$bk"; then say "rolled back: $HOSTS_FILE equals the backup again"; else say "WARNING: $HOSTS_FILE differs from $bk, compare by hand"; fi
  return 6
}

mode_verify() {
  local p c
  p=$(pinned_ip)
  say "pin line(s):"; pin_lines | sed 's/^/    /'; [ -n "$p" ] || say "    none"
  say "system resolver (getent): [$(system_ip)]"
  if c=$(consensus); then say "public DNS consensus: ${c%% *} ($(printf '%s' "$c" | awk '{print $2"/"$3}') agree)"; else say "public DNS consensus: none"; c=""; fi
  say "upstream resolver: $(upstream_state "${c%% *}")"
  [ -n "$p" ] && { if tls_ok "$p"; then say "TLS to pinned $p: Verification OK"; else say "TLS to pinned $p: FAILED"; fi; }
  say "from $SERVICE:"; service_view | sed 's/^/    /'
  say "$SERVICE: $(systemctl is-active "$SERVICE" 2>/dev/null)"
}

# One line for a timer or a monitor; also stored in $STATE_DIR/last-check.
mode_check() {
  local p c cons="" agree="" sys up view status rc msg
  p=$(pinned_ip)
  if c=$(consensus); then cons=${c%% *}; agree=$(printf '%s' "$c" | awk '{print $2"/"$3}'); fi
  sys=$(system_ip)
  up=$(upstream_state "${cons:-none}")
  if [ -z "$p" ]; then
    if [ -n "$sys" ]; then status=OK; rc=0; msg="no pin; the system resolver works ($sys)"
    else status=CRITICAL; rc=2; msg="no pin and $HOST does not resolve: the relay cannot reach KGM"; fi
  elif [ -z "$cons" ]; then
    status=WARNING; rc=1; msg="public DNS gives no agreed address: cannot confirm the pin $p"
  elif [ "$cons" != "$p" ]; then
    status=CRITICAL; rc=2; msg="STALE pin: pinned $p, public DNS $cons ($agree); update or remove the pin"
  elif ! tls_ok "$p"; then
    status=CRITICAL; rc=2; msg="TLS to the pinned $p does not verify for $HOST"
  else
    view=$(service_view)
    if ! printf '%s\n' "$view" | grep -qx "getaddrinfo=$p"; then
      status=CRITICAL; rc=2; msg="$SERVICE does not see the pin ($(printf '%s' "$view" | tr '\n' ' '))"
    elif [ "${up%%(*}" = ok ]; then
      status=WARNING; rc=1; msg="the pin is valid, but the upstream resolver works again ($up): the pin can be removed"
    else
      status=OK; rc=0; msg="pin $p matches public DNS ($agree), TLS verified, $SERVICE sees it; upstream $up"
    fi
  fi
  line="$(date -u '+%F %T UTC') kgm-hosts-pin status=$status: $msg"
  say "$line"
  if mkdir -p "$STATE_DIR" 2>/dev/null; then printf '%s\n' "$line" >"$STATE_DIR/last-check" 2>/dev/null || true; fi
  return "$rc"
}

mode_rollback() {
  need_root
  local bk
  if [ -z "$(pin_lines)" ]; then say "no pin present; nothing changed"; return 0; fi
  bk=$(backup_hosts pre-rollback) || exit 1
  say "backup: $bk"
  remove_pin_lines
  say "pin removed; remaining pin lines: $(pin_lines | wc -l)"
  say "system resolver now: [$(system_ip)] (empty = $HOST does not resolve, as before the pin)"
}

case "${1:-}" in
  precheck) mode_precheck ;;
  apply)    mode_apply ;;
  verify)   mode_verify ;;
  check)    mode_check ;;
  rollback) mode_rollback ;;
  *) say "usage: $0 precheck|apply|verify|check|rollback"; exit 1 ;;
esac
