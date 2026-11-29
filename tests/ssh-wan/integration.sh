#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)
if [[ ${1:-} == --help || ${1:-} == -h ]]; then
  printf '%s\n' 'Usage: bash tests/ssh-wan/integration.sh --disposable-vm' \
    'Runs isolated SSH/PG/firewall tests on an empty Linux Docker validation VM.' \
    'Never use Docker Desktop or a production Docker host. No site inventory is read.'
  exit 0
fi
[[ $# == 1 && $1 == --disposable-vm ]] || { printf 'Specify --disposable-vm on a dedicated validation VM.\n' >&2; exit 2; }
[[ $(uname -s) == Linux && $(id -u) == 0 ]] || { printf 'A root Linux validation VM is required.\n' >&2; exit 2; }
for program in python3 docker ip iptables ip6tables iptables-save ip6tables-save iptables-restore ip6tables-restore openssl ssh-keygen; do
  command -v "$program" >/dev/null || { printf 'Missing test prerequisite: %s\n' "$program" >&2; exit 2; }
done
docker info --format '{{.OperatingSystem}}' | python3 -c 'import sys; s=sys.stdin.read().lower(); assert "docker desktop" not in s, "Docker Desktop is excluded"'
exec python3 "$ROOT/tests/ssh-wan/integration.py" --disposable-vm
