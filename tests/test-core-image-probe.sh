#!/usr/bin/env bash
set -Eeuo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
# shellcheck source=../scripts/probe-core-images.sh
source "$ROOT/scripts/probe-core-images.sh"
# shellcheck source=../config/versions.env
source "$ROOT/config/versions.env"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
export LOG="$work/calls"
cat >"$work/ssh-fixture" <<'SH'
#!/usr/bin/env bash
set -eu
IFS= read -r ref
printf '%s\t%s\t%s\n' "$1" "$2" "$ref" >>"$LOG"
echo 'PRIVATE_HELPER_OUTPUT' >&2
[[ -z ${FAIL_NODE:-} || $1 != "$FAIL_NODE" ]]
SH
chmod +x "$work/ssh-fixture"
# These arrays and the login user are supplied by the real wizard.
# shellcheck disable=SC2034
nodes=(192.0.2.11 192.0.2.12 192.0.2.13 192.0.2.14)
# shellcheck disable=SC2034
voter_numbers=(1 3 4)
# shellcheck disable=SC2034
SSH=("$work/ssh-fixture")
namespace=registry.example.com/team
for user in ops root; do
  : >"$LOG"
  probe_core_images "$namespace" 2>"$work/output"
  [[ $(wc -l <"$LOG") -eq 6 ]]
  for ip in 192.0.2.11 192.0.2.13 192.0.2.14; do
    cmd='timeout -k 2 10 docker manifest inspect "$ref"'
    [[ $user == root ]] || cmd="sudo -n -H $cmd"
    for ref in "$namespace/etcd@${ETCD_IMAGE##*@}" "$namespace/haproxy@${HAPROXY_IMAGE##*@}"; do
      grep -Fxq "$user@$ip"$'\t'"IFS= read -r ref && $cmd"$'\t'"$ref" "$LOG"
    done
  done
  if grep -q 'PRIVATE_HELPER_OUTPUT' "$work/output"; then exit 1; fi
done
: >"$LOG"
export FAIL_NODE="root@192.0.2.13"
if probe_core_images '' 2>"$work/output"; then exit 1; fi
[[ $(wc -l <"$LOG") -eq 6 ]]
grep -Fq "$ETCD_IMAGE" "$LOG"
grep -Fq "$HAPROXY_IMAGE" "$LOG"
grep -Fq '192.0.2.13  upstream  etcd  unavailable' "$work/output"
grep -Fq '192.0.2.14  upstream  haproxy  OK' "$work/output"
echo 'PASS: node-side core image probes check both pinned references on every selected voter'
