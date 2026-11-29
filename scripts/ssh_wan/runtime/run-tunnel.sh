#!/bin/sh
set -eu
ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
fail() { printf 'ssh-wan tunnel: %s\n' "$1" >&2; exit 1; }
protected_file() {
  [ -f "$1" ] && [ ! -L "$1" ] && [ "$(stat -c '%u' "$1")" = 0 ] && [ "$((0$(stat -c '%a' "$1") & 0022))" = 0 ] || fail 'Unowned or writable gateway input'
}
[ "$#" = 1 ] || fail 'A generated tunnel name is required'
case "$1" in ''|*[!a-z0-9_-]*) fail 'Invalid tunnel name' ;; esac
protected_file "$ROOT/gateway.vars"
# This root-validated configuration is generated at deployment time.
# shellcheck source=/dev/null
. "$ROOT/gateway.vars"
[ "$(id -u)" = "$LOCAL_UID" ] || fail 'Use the dedicated unprivileged identity'
config="$ROOT/tunnels/$1.vars"
protected_file "$config"
# This root-validated configuration is generated at deployment time.
# shellcheck source=/dev/null
. "$config"
[ -r "$ROOT/$KEY_FILE" ] && [ ! -L "$ROOT/$KEY_FILE" ] || fail 'Missing dedicated SSH key'
[ "$(stat -c '%u' "$ROOT/$KEY_FILE")" = "$LOCAL_UID" ] && [ "$(stat -c '%a' "$ROOT/$KEY_FILE")" = 400 ] || fail 'SSH key must be owned by the dedicated UID with mode 0400'
protected_file "$ROOT/known_hosts"
protected_file "$ROOT/.boundary-active"
# These tokens are generated from validated numeric addresses and ports; never eval them.
# shellcheck disable=SC2086
set -- $FORWARD_ARGS
exec /usr/bin/ssh -NT -F /dev/null \
  -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
  -o UserKnownHostsFile="$ROOT/known_hosts" -o GlobalKnownHostsFile=/dev/null \
  -o ForwardAgent=no -o ForwardX11=no -o PermitLocalCommand=no \
  -o ControlMaster=no -o ControlPath=none -o Compression=no \
  -o ExitOnForwardFailure=yes -o ServerAliveInterval=5 -o ServerAliveCountMax=3 \
  -o ConnectTimeout=10 -i "$ROOT/$KEY_FILE" -p "$SSH_PORT" "$@" "$SSH_USER@$SSH_HOST"
