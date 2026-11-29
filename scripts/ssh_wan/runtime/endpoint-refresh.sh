#!/bin/sh
set -eu
umask 077
ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
fail() { printf 'ssh-wan endpoint refresh: %s\n' "$1" >&2; exit 1; }
protected_file() {
  [ -f "$1" ] && [ ! -L "$1" ] && [ "$(stat -c '%u' "$1")" = 0 ] && [ "$((0$(stat -c '%a' "$1") & 0022))" = 0 ] || fail 'Unowned or writable gateway input'
}
[ "$(id -u)" = 0 ] || fail 'Run as root'
protected_file "$ROOT/gateway.vars"
# This root-validated configuration is generated at deployment time.
# shellcheck source=/dev/null
. "$ROOT/gateway.vars"
mkdir -p "$ROOT/endpoints"
[ ! -L "$ROOT/endpoints" ] || fail 'Unsafe endpoint cache'
chmod 700 "$ROOT/endpoints"
public_ipv4() {
  awk -F. 'NF!=4 {exit 1} {for(i=1;i<=4;i++) if($i!~/^[0-9]+$/ || $i>255 || length($i)>3) exit 1; if($1==0 || $1==10 || $1==127 || $1>=224 || ($1==169 && $2==254) || ($1==172 && $2>=16 && $2<=31) || ($1==192 && $2==168) || ($1==100 && $2>=64 && $2<=127)) exit 1}' <<EOF
$1
EOF
}
refresh() {
  for config in "$ROOT"/tunnels/*.vars; do
    protected_file "$config"
    # This root-validated configuration is generated at deployment time.
    # shellcheck source=/dev/null
    . "$config"
    case "$SSH_HOST" in *[!0-9.]*) ;; *) continue ;; esac
    candidate=$(nslookup "$SSH_HOST" "$DNS_ADDRESS" 2>/dev/null | awk '/^Name:/ {answer=1} answer && /^Address( [0-9]+)?:/ {print $NF}' | sort -u) || continue
    [ -n "$candidate" ] || continue
    safe=true
    for address in $candidate; do public_ipv4 "$address" || safe=false; done
    [ "$safe" = true ] || { logger -t pgha-wan 'Rejected non-public DDNS response; retaining previous endpoint policy'; continue; }
    previous=''
    [ ! -L "$ROOT/endpoints/$TUNNEL" ] && [ ! -L "$ROOT/endpoints/$TUNNEL.new" ] || fail 'Unsafe endpoint cache'
    if [ -f "$ROOT/endpoints/$TUNNEL" ]; then protected_file "$ROOT/endpoints/$TUNNEL"; previous=$(cat "$ROOT/endpoints/$TUNNEL"); fi
    if [ "$candidate" != "$previous" ]; then
      printf '%s\n' "$candidate" >"$ROOT/endpoints/$TUNNEL.new"
      chmod 600 "$ROOT/endpoints/$TUNNEL.new"
      mv -f -- "$ROOT/endpoints/$TUNNEL.new" "$ROOT/endpoints/$TUNNEL"
    fi
  done
  # Always reconcile: a prior failed transaction must not strand an updated cache.
  if ! "$ROOT/gateway-firewall.sh" --apply; then
    rm -f -- "$ROOT/.boundary-active"
    /etc/init.d/"$SERVICE-ssh" stop || true
    fail 'Policy update failed; dedicated tunnels were stopped'
  fi
  if ! "$ROOT/gateway-firewall.sh" --check >/dev/null; then
    rm -f -- "$ROOT/.boundary-active"
    /etc/init.d/"$SERVICE-ssh" stop || true
    fail 'Local boundary disappeared; dedicated tunnels were stopped'
  fi
}
if [ "${1:-}" = --once ]; then refresh; exit 0; fi
[ "$#" = 0 ] || fail 'Use no arguments or --once'
while :; do refresh; sleep 30; done
