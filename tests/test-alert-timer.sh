#!/usr/bin/env bash
# Run in the same root-owned /run fixture space as test-firewall-gate.sh.
set -Eeuo pipefail
umask 077
repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
fixture=$(mktemp -d /run/one-postgres-ha-alert-test.XXXXXXXX)
mock=$(mktemp -d) # /run can be mounted noexec
trap 'rm -rf -- "$fixture" "$mock"' EXIT
export fixture mock
unset HA_INVENTORY
project=$fixture/controller
units=$fixture/units
service=one-postgres-ha-alerts.service
timer=one-postgres-ha-alerts.timer
mkdir -p "$project/scripts/alerts" "$project/.local/alerts" "$units"
script=$project/scripts/alerts/timer.sh

# No test mode in production. Replace both absolute paths in an isolated copy,
# stopping the parent checks at the container's potentially 1777 /run tmpfs.
sed -f - "$repo/scripts/alerts/timer.sh" >"$script" <<'SED'
s|^unit_dir=/etc/systemd/system$|unit_dir=$fixture/units|
s|\$path != / |$path != /run |
s|^ctl=/usr/bin/systemctl$|ctl=$mock/systemctl|
SED
grep -Fxq "unit_dir=\$fixture/units" "$script"
grep -Fxq "ctl=\$mock/systemctl" "$script"
cat >"$mock/systemctl" <<'STUB'
#!/bin/bash
set -eu
printf '%s\n' "$*" >>"$fixture/calls"
case "$*" in
  'show --all --property=FragmentPath,DropInPaths '*)
    file=$fixture/units/${!#}
    [[ -e $file ]] || file=''
    printf 'FragmentPath=%s\nDropInPaths=%s\n' "${FOREIGN:-$file}" "${OVERRIDE:-}"
    ;;
  'show --property=UnitFileState,'*) echo 'ActiveState=active' ;;
  'daemon-reload'|'enable --now one-postgres-ha-alerts.timer'|'is-active --quiet one-postgres-ha-alerts.timer') ;;
  'disable --now one-postgres-ha-alerts.timer') [[ ! -f $fixture/fail-disable ]] ;;
  *) exit 98 ;;
esac
STUB
chmod +x "$mock/systemctl"
cat >"$project/ops.sh" <<'STUB'
#!/bin/bash
set -eu
[[ $* == 'alerts check' ]]
printf 'check\n' >>"$fixture/checks"
grep -Fxq '{"test":true}' .local/alerts/config.json
STUB
printf 'fixture\n' >"$project/.local/inventory.yml"
config=$project/.local/alerts/config.json
printf 'retained\n' >"$project/.local/alerts/events.jsonl"
refuse() {
  if bash "$script" "$@" >"$fixture/output" 2>&1; then
    printf 'expected refusal: %s\n' "$*" >&2
    exit 1
  fi
}
assert_read_only() {
  if grep -Ev '^show ' "$fixture/calls"; then echo 'unexpected systemd write' >&2; exit 1; fi
}

bash "$script" status | grep -Fq 'not installed'
refuse enable
grep -Fq '.local/known_hosts' "$fixture/output"
printf 'fixture\n' >"$project/.local/known_hosts"
refuse enable
grep -Fq 'configure alerts' "$fixture/output"
printf '{}\n' >"$config"
refuse enable
grep -Fxq check "$fixture/checks"
printf '{"test":true}\n' >"$config"
refuse enable extra
HA_INVENTORY=/unexpected refuse enable
chmod g+w "$project"
refuse enable
chmod g-w "$project"
chmod g+w "$units"
refuse enable
chmod g-w "$units"
chmod o+w "$project/ops.sh"
refuse enable
chmod o-w "$project/ops.sh"
ln -s "$project/ops.sh" "$project/scripts/alias"
refuse enable
rm -- "$project/scripts/alias"
mv -- "$project" "$fixture/bad%n"
script=$fixture/bad%n/scripts/alerts/timer.sh refuse enable
mv -- "$fixture/bad%n" "$project"
FOREIGN=/usr/lib/systemd/system/foreign.service refuse enable
ln -s "$fixture/outside" "$units/$timer"
refuse enable
[[ ! -e $units/$service && ! -e $fixture/outside && -L $units/$timer ]]
rm -- "$units/$timer"
assert_read_only

bash "$script" enable >"$fixture/output"
grep -Fxq "WorkingDirectory=$project" "$units/$service"
grep -Fxq "ExecStart=/bin/bash $project/ops.sh alerts run" "$units/$service"
grep -Fxq 'OnUnitActiveSec=60s' "$units/$timer"
grep -Fxq 'OnActiveSec=60s' "$units/$timer"
grep -Fxq 'enable --now one-postgres-ha-alerts.timer' "$fixture/calls"
inode=$(stat -c %i "$units/$service")
bash "$script" enable >"$fixture/output"
[[ $(stat -c %i "$units/$service") == "$inode" ]]
: >"$fixture/calls"
bash "$script" status | grep -Fq ActiveState=active
cp -R "$project" "$fixture/other"
script=$fixture/other/scripts/alerts/timer.sh refuse enable
script=$fixture/other/scripts/alerts/timer.sh refuse disable
OVERRIDE=/run/foreign.conf refuse disable
cp -p "$units/$timer" "$fixture/original"
printf '# operator override\n' >>"$units/$timer"
refuse disable
refuse enable
grep -Fxq '# operator override' "$units/$timer"
[[ -f $units/$service ]]
assert_read_only
cp -p "$fixture/original" "$units/$timer"
touch "$fixture/fail-disable"
refuse disable
[[ -f $units/$timer && -f $units/$service ]]
rm -- "$fixture/fail-disable"
printf '{}\n' >"$config" # Broken configuration must not prevent shutdown.
bash "$script" disable >"$fixture/output"
[[ ! -e $units/$timer && ! -e $units/$service ]]
grep -Fxq '{}' "$config"
grep -Fxq retained "$project/.local/alerts/events.jsonl"
: >"$fixture/calls"
bash "$script" disable >"$fixture/output"
assert_read_only
echo 'PASS: opt-in controller timer, safe ownership, repeatable enable/disable and log retention'
