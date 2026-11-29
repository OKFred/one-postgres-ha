#!/bin/sh
set -eu
umask 077
ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
fail() { printf 'ssh-wan gateway install: %s\n' "$1" >&2; exit 1; }
protected_file() {
  [ -f "$1" ] && [ ! -L "$1" ] && [ "$(stat -c '%u' "$1")" = "$(id -u)" ] && [ "$((0$(stat -c '%a' "$1") & 0022))" = 0 ] || fail 'Unowned or writable gateway input'
}
protected_directory() {
  [ -d "$1" ] && [ ! -L "$1" ] && [ "$(stat -c '%u' "$1")" = 0 ] && [ "$((0$(stat -c '%a' "$1") & 0022))" = 0 ] || fail 'Unowned or writable gateway installation directory'
}
mode=${1:---plan}
case "$mode" in --plan|--apply|--check|--remove) ;; *) fail 'Use --plan, --apply, --check or --remove' ;; esac
[ "$#" -le 1 ] || fail 'Unexpected arguments'
if [ "$mode" != --plan ]; then
  [ "$(id -u)" = 0 ] || fail 'Run as root'
  parent=$ROOT
  while :; do
    protected_directory "$parent"
    [ "$parent" != / ] || break
    parent=$(dirname -- "$parent")
  done
fi
protected_file "$ROOT/gateway.vars"
# This root-validated configuration is generated at deployment time.
# shellcheck source=/dev/null
. "$ROOT/gateway.vars"
ACCOUNT_MARKER="pgha-wan-$INSTANCE-$NODE"
if [ "$mode" = --plan ]; then
  printf '{"instance":"%s","gateway":"%s","service":"%s","user":"%s","uid":%s,"modified":false}\n' "$INSTANCE" "$NODE" "$SERVICE" "$LOCAL_USER" "$LOCAL_UID"
  exit 0
fi
[ "$(id -u)" = 0 ] || fail 'Run as root'
[ "$ROOT" = "$INSTALL_ROOT" ] || fail 'Copy the private bundle to its exact generated install path first'
case "$INSTALL_ROOT" in "/opt/one-postgres-ha-wan/$INSTANCE/gateway-$NODE") ;; *) fail 'Unexpected project installation namespace' ;; esac
[ "$(stat -c '%u' "$ROOT")" = 0 ] || fail 'Bundle must be owned by root'
for tool in nft ssh nslookup ubus; do command -v "$tool" >/dev/null || fail "Missing tool: $tool"; done
[ -f /etc/rc.common ] && [ -d /etc/init.d ] || fail 'OpenWrt procd is required'
if [ "$mode" = --apply ]; then
  for parent in /opt /opt/one-postgres-ha-wan "/opt/one-postgres-ha-wan/$INSTANCE"; do
    [ -d "$parent" ] && [ ! -L "$parent" ] && [ "$(stat -c '%u' "$parent")" = 0 ] || fail 'Unowned or unsafe gateway parent'
    [ "$((0$(stat -c '%a' "$parent") & 0022))" = 0 ] || fail 'Gateway parent is writable by another identity'
    [ "$parent" = /opt ] || chmod a+x "$parent"
  done
fi
for suffix in fw ssh; do
  target="/etc/init.d/$SERVICE-$suffix"
  if [ -e "$target" ] || [ -L "$target" ]; then
    [ -f "$target" ] && [ ! -L "$target" ] && grep -F "# pgha-wan $INSTANCE:$NODE" "$target" >/dev/null || fail 'Unowned init service'
  fi
done
if [ "$mode" = --check ]; then
  [ "$(id -u "$LOCAL_USER")" = "$LOCAL_UID" ] || fail 'Dedicated identity is missing'
  [ "$(awk -F: -v user="$LOCAL_USER" '$1==user {print $5}' /etc/passwd)" = "$ACCOUNT_MARKER" ] || fail 'Dedicated identity ownership mismatch'
  "$ROOT/gateway-firewall.sh" --check
  [ ! -f "$ROOT/ssh-server/ssh-server-install.sh" ] || "$ROOT/ssh-server/ssh-server-install.sh" --check
  exit 0
fi
if [ "$mode" = --remove ]; then
  [ ! -x "/etc/init.d/$SERVICE-ssh" ] || "/etc/init.d/$SERVICE-ssh" stop
  [ ! -f "$ROOT/ssh-server/ssh-server-install.sh" ] || "$ROOT/ssh-server/ssh-server-install.sh" --remove
  attempts=0
  while pgrep -u "$LOCAL_UID" >/dev/null 2>&1; do
    [ "$attempts" -lt 10 ] || fail 'Dedicated UID still has running processes; its deny policy was retained'
    attempts=$((attempts + 1)); sleep 1
  done
  [ ! -x "/etc/init.d/$SERVICE-fw" ] || "/etc/init.d/$SERVICE-fw" stop
  "$ROOT/gateway-firewall.sh" --remove
  for suffix in fw ssh; do
    target="/etc/init.d/$SERVICE-$suffix"
    if [ -f "$target" ]; then "$target" disable; rm -f -- "$target"; fi
  done
  if [ -d "$ROOT/keys" ] && [ ! -L "$ROOT/keys" ]; then
    for key in "$ROOT"/keys/*; do [ ! -f "$key" ] || { chown 0:0 "$key"; chmod 400 "$key"; }; done
    chown 0:0 "$ROOT/keys"; chmod 700 "$ROOT/keys"
  fi
  if id "$LOCAL_USER" >/dev/null 2>&1; then
    [ "$(id -u "$LOCAL_USER")" = "$LOCAL_UID" ] && [ "$(awk -F: -v user="$LOCAL_USER" '$1==user {print $5}' /etc/passwd)" = "$ACCOUNT_MARKER" ] || fail 'Dedicated user ownership mismatch'
    if command -v userdel >/dev/null; then userdel "$LOCAL_USER"; else deluser "$LOCAL_USER"; fi
    if command -v groupdel >/dev/null; then groupdel "$LOCAL_USER" 2>/dev/null || true; else delgroup "$LOCAL_USER" 2>/dev/null || true; fi
  fi
  # Credentials and the private bundle remain for inspection or a controlled retry.
  printf '{"instance":"%s","gateway":"%s","removed":"owned-services-and-policy","private_bundle_retained":true}\n' "$INSTANCE" "$NODE"
  exit 0
fi
if id "$LOCAL_USER" >/dev/null 2>&1; then
  [ "$(id -u "$LOCAL_USER")" = "$LOCAL_UID" ] || fail 'Dedicated user has a different UID'
  [ "$(awk -F: -v user="$LOCAL_USER" '$1==user {print $5}' /etc/passwd)" = "$ACCOUNT_MARKER" ] || fail 'Refusing to adopt an unrelated user'
else
  if awk -F: -v uid="$LOCAL_UID" '$3==uid {found=1} END {exit !found}' /etc/passwd; then fail 'Dedicated UID is already assigned'; fi
  command -v adduser >/dev/null && command -v addgroup >/dev/null || fail 'Prepare the dedicated account first; automatic package changes are not performed'
  command -v delgroup >/dev/null || fail 'BusyBox delgroup is required for safe account-creation retries'
  if awk -F: -v name="$LOCAL_USER" -v gid="$LOCAL_UID" '$1==name || $3==gid {found=1} END {exit !found}' /etc/group; then fail 'An unrelated group already uses the dedicated name or GID'; fi
  addgroup -g "$LOCAL_UID" "$LOCAL_USER"
  if ! adduser -D -H -s /bin/false -h /var/empty -g "$ACCOUNT_MARKER" -G "$LOCAL_USER" -u "$LOCAL_UID" "$LOCAL_USER"; then
    if ! id "$LOCAL_USER" >/dev/null 2>&1 && awk -F: -v name="$LOCAL_USER" -v gid="$LOCAL_UID" '$1==name && $3==gid && $4=="" {found=1} END {exit !found}' /etc/group && ! awk -F: -v gid="$LOCAL_UID" '$4==gid {found=1} END {exit !found}' /etc/passwd; then
      delgroup "$LOCAL_USER" || fail 'Account creation failed; its new group needs manual inspection'
    fi
    fail 'Dedicated account creation failed; only its newly-created unused group was eligible for removal'
  fi
fi
protected_file "$ROOT/known_hosts"
chmod 644 "$ROOT/known_hosts"
[ -d "$ROOT/tunnels" ] && [ ! -L "$ROOT/tunnels" ] && [ "$(stat -c '%u' "$ROOT/tunnels")" = 0 ] || fail 'Unsafe tunnel policy directory'
chmod 755 "$ROOT" "$ROOT/tunnels"
for file in "$ROOT/gateway.vars" "$ROOT"/tunnels/*.vars "$ROOT"/tunnels/*.targets; do protected_file "$file"; chmod 644 "$file"; done
protected_file "$ROOT/run-tunnel.sh"
chmod 755 "$ROOT/run-tunnel.sh"
[ -d "$ROOT/keys" ] && [ ! -L "$ROOT/keys" ] || fail 'Provide dedicated keys first'
chown "$LOCAL_UID:$LOCAL_UID" "$ROOT/keys"
chmod 700 "$ROOT/keys"
for config in "$ROOT"/tunnels/*.vars; do
  protected_file "$config"
  # This root-validated configuration is generated at deployment time.
  # shellcheck source=/dev/null
  . "$config"
  [ -f "$ROOT/$KEY_FILE" ] && [ ! -L "$ROOT/$KEY_FILE" ] || fail 'Missing regular dedicated key'
  chown "$LOCAL_UID:$LOCAL_UID" "$ROOT/$KEY_FILE"
  chmod 400 "$ROOT/$KEY_FILE"
done
[ ! -f "$ROOT/ssh-server/ssh-server-install.sh" ] || "$ROOT/ssh-server/ssh-server-install.sh" --apply
for suffix in fw ssh; do
  cp "$ROOT/procd-$suffix" "/etc/init.d/$SERVICE-$suffix"
  chmod 755 "/etc/init.d/$SERVICE-$suffix"
done
"/etc/init.d/$SERVICE-fw" start
"/etc/init.d/$SERVICE-ssh" start
"/etc/init.d/$SERVICE-fw" enable
"/etc/init.d/$SERVICE-ssh" enable
printf '{"instance":"%s","gateway":"%s","operation":"installed"}\n' "$INSTANCE" "$NODE"
