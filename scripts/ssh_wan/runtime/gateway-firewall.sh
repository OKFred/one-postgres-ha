#!/bin/sh
set -eu
umask 077
ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
fail() { printf 'ssh-wan gateway firewall: %s\n' "$1" >&2; exit 1; }
protected_file() {
  [ -f "$1" ] && [ ! -L "$1" ] && [ "$(stat -c '%u' "$1")" = "$2" ] && [ "$((0$(stat -c '%a' "$1") & 0022))" = 0 ] || fail 'Unowned or writable policy file'
}
MODE=${1:---plan}
[ "$#" -le 1 ] || fail 'Use --plan, --apply, --check or --remove'
case "$MODE" in --plan|--apply|--check|--remove) ;; *) fail 'Invalid operation' ;; esac
for file in "$ROOT/gateway.vars" "$ROOT/gateway-firewall.sh"; do
  protected_file "$file" "$(id -u)"
done
# This root-validated configuration is generated at deployment time.
# shellcheck source=/dev/null
. "$ROOT/gateway.vars"
case "$INSTANCE:$NODE:$TABLE:$LOCAL_UID" in *[!a-zA-Z0-9_:-]*) fail 'Invalid generated identity' ;; esac
[ "$LOCAL_UID" -ge 1000 ] && [ "$LOCAL_UID" -le 65533 ] || fail 'A dedicated non-root UID is required'
if [ "$MODE" = --plan ]; then
  printf '{"instance":"%s","gateway":"%s","uid":%s,"operation":"gateway-firewall-preview","modified":false}\n' "$INSTANCE" "$NODE" "$LOCAL_UID"
  exit 0
fi
[ "$(id -u)" = 0 ] || fail 'Run as root'
command -v nft >/dev/null || fail 'nftables is required'
for file in .nft-current .gateway-policy.new .gateway-policy.sha256; do [ ! -L "$ROOT/$file" ] || fail 'Unsafe policy receipt'; done
existing=false
if nft list table inet "$TABLE" >"$ROOT/.nft-current" 2>/dev/null; then
  grep -F "comment \"$MARKER\"" "$ROOT/.nft-current" >/dev/null || fail 'Refusing to change an unowned nft table'
  existing=true
fi
rm -f -- "$ROOT/.nft-current"
if [ "$MODE" = --check ]; then
  [ "$existing" = true ] || fail 'Gateway boundary is missing'
  protected_file "$ROOT/.gateway-policy" 0
  protected_file "$ROOT/.gateway-policy.sha256" 0
  actual=$(nft -n list table inet "$TABLE" | sha256sum) || fail 'Cannot inspect gateway boundary'
  [ "$actual" = "$(cat "$ROOT/.gateway-policy.sha256")" ] || fail 'Gateway boundary changed after activation'
  nft -n list chain inet "$TABLE" output | grep -F "meta skuid $LOCAL_UID jump permitted" >/dev/null || fail 'UID boundary hook is missing'
  nft -n list chain inet "$TABLE" permitted | grep -F 'reject' >/dev/null || fail 'UID boundary default deny is missing'
  printf '{"instance":"%s","gateway":"%s","firewall":"verified"}\n' "$INSTANCE" "$NODE"
  exit 0
fi
if [ "$MODE" = --remove ]; then
  if [ -f "$ROOT/.tunnels-running" ] || pgrep -u "$LOCAL_UID" >/dev/null 2>&1; then fail 'Stop the dedicated SSH processes before removing their boundary'; fi
  if [ "$existing" = true ]; then nft delete table inet "$TABLE"; fi
  rm -f -- "$ROOT/.gateway-policy" "$ROOT/.gateway-policy.sha256"
  printf '{"instance":"%s","gateway":"%s","operation":"gateway-firewall-remove"}\n' "$INSTANCE" "$NODE"
  exit 0
fi
work=$(mktemp "$ROOT/.gateway-policy.XXXXXXXX")
trap 'rm -f -- "$work" "$work.endpoints"' EXIT
[ "$existing" != true ] || printf 'delete table inet %s\n' "$TABLE" >>"$work"
printf 'table inet %s {\n comment "%s"\n' "$TABLE" "$MARKER" >>"$work"
printf ' set endpoints { type ipv4_addr . inet_service; elements = { ' >>"$work"
: >"$work.endpoints"
for config in "$ROOT"/tunnels/*.vars; do
  protected_file "$config" 0
  unset ENDPOINT_IPS SSH_PORT TUNNEL
  # This root-validated configuration is generated at deployment time.
  # shellcheck source=/dev/null
  . "$config"
  addresses=$ENDPOINT_IPS
  if [ -f "$ROOT/endpoints/$TUNNEL" ]; then
    protected_file "$ROOT/endpoints/$TUNNEL" 0
    addresses=$(cat "$ROOT/endpoints/$TUNNEL")
  fi
  for address in $addresses; do
    case "$address" in ''|*[!0-9.]*) fail 'Invalid cached endpoint' ;; esac
    printf '%s . %s\n' "$address" "$SSH_PORT" >>"$work.endpoints"
  done
done
sort -u "$work.endpoints" | awk 'BEGIN {separator=""} {printf "%s%s",separator,$0; separator=", "}' >>"$work"
printf ' } }\n chain output { type filter hook output priority -50; policy accept; meta skuid %s jump permitted; }\n' "$LOCAL_UID" >>"$work"
printf ' chain permitted {\n ct direction reply ct state established,related accept\n ip daddr . tcp dport @endpoints accept\n' >>"$work"
printf ' ip daddr %s udp dport 53 accept\n ip daddr %s tcp dport 53 accept\n' "$DNS_ADDRESS" "$DNS_ADDRESS" >>"$work"
for targets in "$ROOT"/tunnels/*.targets; do
  protected_file "$targets" 0
  while read -r address port; do
    case "$address" in \#*|'') continue ;; *[!0-9.]*) fail 'Invalid fixed destination' ;; esac
    case "$port" in ''|*[!0-9]*) fail 'Invalid fixed destination port' ;; esac
    [ "$port" -ge 1024 ] && [ "$port" -le 65535 ] || fail 'Privileged management ports are forbidden'
    printf ' ip daddr %s tcp dport %s accept\n' "$address" "$port" >>"$work"
  done <"$targets"
done
printf ' reject with icmpx type admin-prohibited\n }\n}\n' >>"$work"
nft -c -f "$work" || fail 'Policy validation failed; previous boundary was retained'
nft -f "$work" || fail 'Policy update failed; do not start SSH'
# Store a transaction that replaces this owned table; validation has no side effects.
if [ "$existing" != true ]; then
  { printf 'delete table inet %s\n' "$TABLE"; cat "$work"; } >"$ROOT/.gateway-policy.new"
else
  cat "$work" >"$ROOT/.gateway-policy.new"
fi
chmod 600 "$ROOT/.gateway-policy.new"
mv -f -- "$ROOT/.gateway-policy.new" "$ROOT/.gateway-policy"
nft -n list table inet "$TABLE" | sha256sum >"$ROOT/.gateway-policy.sha256"
chmod 600 "$ROOT/.gateway-policy.sha256"
printf '{"instance":"%s","gateway":"%s","operation":"gateway-firewall-apply"}\n' "$INSTANCE" "$NODE"
