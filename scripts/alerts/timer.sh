#!/usr/bin/env bash
# Local controller only. No SSH, Ansible, or site configuration changes here.
set -Eeuo pipefail
umask 077
export LC_ALL=C
unset CDPATH
cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
root=$PWD
unit_dir=/etc/systemd/system
ctl=/usr/bin/systemctl
timer=one-postgres-ha-alerts.timer
service=one-postgres-ha-alerts.service

die() { printf 'alerts timer: %s\n' "$*" >&2; exit 2; }
check_directory() {
  local path=$1 mode
  while [[ $path != / ]]; do
    mode=$(stat -c %a -- "$path")
    if [[ ! -O $path || -L $path ]] || (( 8#$mode & 022 )); then
      die 'directories must be root-owned, without symlinks or group/world writes'
    fi
    path=$(dirname -- "$path")
  done
}

[[ $# == 1 && $1 =~ ^(enable|disable|status)$ ]] || die 'expected enable, disable or status'
[[ $root =~ ^/[A-Za-z0-9_./-]+$ ]] || die 'unsafe controller path'
[[ -x $ctl && -d $unit_dir && ! -L $unit_dir ]] || die 'systemd is required on this controller'
if [[ $1 != status ]]; then
  (( EUID == 0 )) || die 'run as root on the controller'
  check_directory "$unit_dir"
  # Also serialize competing installs from different checkouts.
  exec 9<"$unit_dir"
  flock -n 9 || die 'another timer operation is in progress'
fi

check_controller() {
  local unsafe
  [[ ${HA_INVENTORY:-$root/.local/inventory.yml} == "$root/.local/inventory.yml" ]] ||
    die 'the timer uses only .local/inventory.yml'
  [[ -s .local/inventory.yml && -f .local/inventory.yml && -s .local/known_hosts &&
     -f .local/known_hosts ]] || die 'configure inventory and verified .local/known_hosts first'
  [[ -s .local/alerts/config.json && -f .local/alerts/config.json && -f ops.sh ]] ||
    die 'configure alerts first'
  check_directory "$root"
  unsafe=$(find . -path ./.git -prune -o \( ! -uid 0 -o -perm /022 -o -type l \) -print -quit)
  [[ -z $unsafe ]] || die 'controller files must be root-owned, without symlinks or group/world writes'
  # Check the saved controller settings that systemd will actually use.
  unset HA_TOOLS_IMAGE HA_SSH_KEY HA_DOWNLOAD_SOURCE
  /bin/bash "$root/ops.sh" alerts check
}

render() {
  printf '# one-postgres-ha alerts controller=%s\n' "$root"
  if [[ $1 == "$service" ]]; then
    cat <<EOF
[Unit]
Description=PostgreSQL HA controller alert check
After=network-online.target docker.service

[Service]
Type=oneshot
WorkingDirectory=$root
ExecStart=/bin/bash $root/ops.sh alerts run
UMask=0077
TimeoutStartSec=180s
EOF
  else
    cat <<EOF
[Unit]
Description=PostgreSQL HA controller alerts every minute

[Timer]
OnActiveSec=60s
OnUnitActiveSec=60s
AccuracySec=1s
Unit=$service

[Install]
WantedBy=timers.target
EOF
  fi
}

# Require an exact match, including the physical checkout path. A unit in
# another systemd search directory or with effective overrides is also foreign.
check_unit() {
  local unit=$1 file=$unit_dir/$1 properties key value fragment=unknown overrides=unknown
  if [[ -e $file || -L $file ]]; then
    if [[ ! -f $file || -L $file || $(stat -c %u:%a "$file") != 0:644 ]] ||
       ! cmp -s "$file" <(render "$unit"); then
      die "refusing foreign or modified $unit"
    fi
  fi
  properties=$("$ctl" show --all --property=FragmentPath,DropInPaths "$unit")
  while IFS='=' read -r key value; do
    case $key in
      FragmentPath) fragment=$value ;;
      DropInPaths) overrides=$value ;;
    esac
  done <<<"$properties"
  [[ -z $overrides && ! -e $file.d && ! -L $file.d ]] || die "refusing overrides for $unit"
  [[ ( -z $fragment && $2 == before ) || ( $fragment == "$file" && -f $file ) ]] ||
    die "unexpected systemd source for $unit"
}

if [[ $1 == enable ]]; then check_controller; fi
check_unit "$service" before
check_unit "$timer" before
case $1 in
  enable)
    stage=$(mktemp -d "$unit_dir/.one-postgres-ha-alerts.XXXXXXXX")
    trap 'rm -f -- "$stage/$service" "$stage/$timer"; rmdir -- "$stage"' EXIT
    for unit in "$service" "$timer"; do
      [[ ! -e $unit_dir/$unit ]] || continue
      render "$unit" >"$stage/$unit"
      chmod 0644 "$stage/$unit"
      ln -T -- "$stage/$unit" "$unit_dir/$unit"
    done
    "$ctl" daemon-reload
    check_unit "$service" after
    check_unit "$timer" after
    "$ctl" enable --now "$timer"
    "$ctl" is-active --quiet "$timer"
    printf 'Enabled %s on this controller.\n' "$timer"
    ;;
  disable)
    if [[ -e $unit_dir/$timer || -e $unit_dir/$service ]]; then
      if [[ -e $unit_dir/$timer ]]; then "$ctl" disable --now "$timer"; fi
      rm -f -- "$unit_dir/$timer" "$unit_dir/$service"
      "$ctl" daemon-reload
    fi
    printf 'Disabled %s. Alert configuration and logs retained.\n' "$timer"
    ;;
  status)
    if [[ ! -e $unit_dir/$timer && ! -e $unit_dir/$service ]]; then
      printf '%s is not installed.\n' "$timer"
    else
      check_unit "$service" after
      check_unit "$timer" after
      "$ctl" show --property=UnitFileState,ActiveState,SubState,LastTriggerUSec,NextElapseUSecMonotonic "$timer"
    fi
    ;;
esac
