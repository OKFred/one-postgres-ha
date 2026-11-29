#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
fail() { printf 'ssh-wan firewall: %s\n' "$1" >&2; exit 1; }
MODE=${1:---plan}
[[ $# -le 1 ]] || fail 'Use --plan, --apply, --check or --remove'
case "$MODE" in --plan|--apply|--check|--remove) ;; *) fail 'Invalid operation' ;; esac
[[ ! -L "$ROOT/node.vars" && -f "$ROOT/node.vars" ]] || fail 'Missing regular node policy'
for file in "$ROOT/node.vars" "$ROOT/node-firewall.sh" "$ROOT/rules.v4" "$ROOT/rules.v6"; do
  [[ -f "$file" && ! -L "$file" && $(stat -c '%u' "$file") == "$(id -u)" ]] || fail 'Unowned or unsafe policy file'
  permissions=$(stat -c '%a' "$file")
  (( (8#$permissions & 0022) == 0 )) || fail 'Policy is writable by another identity'
done
# This is root-owned generated code, never a user-supplied shell configuration.
# This root-validated configuration is generated at deployment time.
# shellcheck source=/dev/null
source "$ROOT/node.vars"
[[ "$INSTANCE" =~ ^[a-f0-9]{16}$ && "$NODE" =~ ^[a-z][a-z0-9_-]*$ && "$BRIDGE" =~ ^pgw[a-f0-9]{8}[123]$ ]] || fail 'Invalid generated identity'
[[ "$NETWORK" =~ ^[a-z][a-z0-9_-]*$ && "$MARKER" == "pgha-wan:$INSTANCE:$NODE" ]] || fail 'Inconsistent generated identity'
if [[ "$MODE" == --plan ]]; then
  printf '{"instance":"%s","node":"%s","bridge":"%s","operation":"firewall-preview","modified":false}\n' "$INSTANCE" "$NODE" "$BRIDGE"
  exit 0
fi
[[ $(id -u) == 0 ]] || fail 'Run as root'
for tool in docker iptables ip6tables iptables-restore ip6tables-restore sha256sum mktemp flock; do
  command -v "$tool" >/dev/null || fail "Missing required tool: $tool"
done
[[ ! -L "$ROOT/.firewall.lock" ]] || fail 'Unsafe firewall lock'
exec 9>"$ROOT/.firewall.lock"
flock -n 9 || fail 'Another firewall operation is running'
owner=$(docker network inspect --format "{{ index .Labels \"$OWNER_LABEL\" }}" "$NETWORK") || fail 'Cannot inspect owned Docker network'
node_owner=$(docker network inspect --format "{{ index .Labels \"$NODE_LABEL\" }}" "$NETWORK") || fail 'Cannot inspect network node identity'
device=$(docker network inspect --format '{{ index .Options "com.docker.network.bridge.name" }}' "$NETWORK") || fail 'Cannot inspect bridge device'
[[ "$owner" == "$INSTANCE" && "$node_owner" == "$NODE" && "$device" == "$BRIDGE" ]] || fail 'Docker network ownership mismatch'
[[ $(docker network inspect --format '{{.EnableIPv6}}' "$NETWORK") == false ]] || fail 'The isolated network must disable IPv6'
iptables --wait 5 -S DOCKER-USER >/dev/null || fail 'Docker iptables backend with DOCKER-USER is required'
ip6tables --wait 5 -S FORWARD >/dev/null || fail 'IPv6 filter hooks are required'

owned_chain() {
  local binary=$1 chain=$2 content line
  if ! content=$("$binary" --wait 5 -S "$chain" 2>/dev/null); then return 1; fi
  while IFS= read -r line; do
    [[ "$line" != -A* || "$line" == *"--comment \"$MARKER\""* || "$line" == *"--comment $MARKER"* ]] || fail 'Refusing to overwrite an unrelated chain'
  done <<<"$content"
  [[ "$content" == *"$MARKER"* ]] || fail 'Refusing to adopt an unmarked chain'
}
snapshot() {
  local binary parent
  for binary in iptables ip6tables; do
    parent=DOCKER-USER
    [[ "$binary" == iptables ]] || parent=FORWARD
    "$binary" --wait 5 -S "$CHAIN" || return 1
    "$binary" --wait 5 -S "$INPUT_CHAIN" || return 1
    "$binary" --wait 5 -C "$parent" -i "$BRIDGE" -j "$CHAIN" || return 1
    "$binary" --wait 5 -C "$parent" -o "$BRIDGE" -j "$CHAIN" || return 1
    "$binary" --wait 5 -C INPUT -i "$BRIDGE" -j "$INPUT_CHAIN" || return 1
  done
}
if [[ "$MODE" == --check ]]; then
  [[ -f "$ROOT/.firewall.sha256" && ! -L "$ROOT/.firewall.sha256" && $(stat -c '%u' "$ROOT/.firewall.sha256") == 0 ]] || fail 'Firewall has no protected activation receipt'
  actual=$(snapshot | sha256sum) || fail 'Firewall rules or jumps are missing'
  [[ "$actual" == "$(cat "$ROOT/.firewall.sha256")" ]] || fail 'Firewall rules changed after activation'
  printf '{"instance":"%s","node":"%s","firewall":"verified"}\n' "$INSTANCE" "$NODE"
  exit 0
fi
for binary in iptables ip6tables; do
  owned_chain "$binary" "$CHAIN" || true
  owned_chain "$binary" "$INPUT_CHAIN" || true
done
if [[ "$MODE" == --remove ]]; then
  [[ -z $(docker ps -q --filter "network=$NETWORK") ]] || fail 'Stop containers on the isolated network before removing its boundary'
fi
work=$(mktemp -d "$ROOT/.firewall.XXXXXXXX")
trap 'rm -f -- "$work/v4" "$work/v6"; rmdir -- "$work"' EXIT
for family in 4 6; do
  binary=iptables restore=iptables-restore rules="$ROOT/rules.v4" parent=DOCKER-USER
  [[ "$family" == 4 ]] || { binary=ip6tables; restore=ip6tables-restore; rules="$ROOT/rules.v6"; parent=FORWARD; }
  if [[ "$MODE" == --apply ]]; then
    cat "$rules" >"$work/v$family"
    "$binary" --wait 5 -C "$parent" -i "$BRIDGE" -j "$CHAIN" 2>/dev/null || printf -- '-I %s 1 -i %s -j %s\n' "$parent" "$BRIDGE" "$CHAIN" >>"$work/v$family"
    "$binary" --wait 5 -C "$parent" -o "$BRIDGE" -j "$CHAIN" 2>/dev/null || printf -- '-I %s 1 -o %s -j %s\n' "$parent" "$BRIDGE" "$CHAIN" >>"$work/v$family"
    "$binary" --wait 5 -C INPUT -i "$BRIDGE" -j "$INPUT_CHAIN" 2>/dev/null || printf -- '-I INPUT 1 -i %s -j %s\n' "$BRIDGE" "$INPUT_CHAIN" >>"$work/v$family"
  else
    printf '*filter\n' >"$work/v$family"
    "$binary" --wait 5 -C "$parent" -i "$BRIDGE" -j "$CHAIN" 2>/dev/null && printf -- '-D %s -i %s -j %s\n' "$parent" "$BRIDGE" "$CHAIN" >>"$work/v$family"
    "$binary" --wait 5 -C "$parent" -o "$BRIDGE" -j "$CHAIN" 2>/dev/null && printf -- '-D %s -o %s -j %s\n' "$parent" "$BRIDGE" "$CHAIN" >>"$work/v$family"
    "$binary" --wait 5 -C INPUT -i "$BRIDGE" -j "$INPUT_CHAIN" 2>/dev/null && printf -- '-D INPUT -i %s -j %s\n' "$BRIDGE" "$INPUT_CHAIN" >>"$work/v$family"
    for chain in "$CHAIN" "$INPUT_CHAIN"; do
      if owned_chain "$binary" "$chain"; then printf -- '-F %s\n-X %s\n' "$chain" "$chain" >>"$work/v$family"; fi
    done
  fi
  printf 'COMMIT\n' >>"$work/v$family"
  "$restore" --wait 5 --noflush --test <"$work/v$family" || fail 'Policy validation failed; existing rules were retained'
done
# Each family is committed atomically; services must not start until --check passes.
iptables-restore --wait 5 --noflush <"$work/v4"
ip6tables-restore --wait 5 --noflush <"$work/v6"
if [[ "$MODE" == --apply ]]; then
  [[ ! -L "$ROOT/.firewall.sha256" ]] || fail 'Unsafe activation receipt'
  snapshot | sha256sum >"$ROOT/.firewall.sha256"
  chmod 600 "$ROOT/.firewall.sha256"
else
  rm -f -- "$ROOT/.firewall.sha256"
fi
printf '{"instance":"%s","node":"%s","operation":"%s","modified":true}\n' "$INSTANCE" "$NODE" "${MODE#--}"
