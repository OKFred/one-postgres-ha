#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
if [[ ${1:-help} == help || ${1:-} == --help || ${1:-} == -h ]]; then
  cat <<'HELP'
Usage: bash ops.sh ssh-wan COMMAND [OPTIONS]
  init       Create an ignored, disabled experimental JSON configuration
  validate   Validate configuration without generating files
  plan       Show fixed destinations and isolation requirements (no remote changes)
  render     Generate private node and gateway bundles (no remote changes)
  export     Export only one node/gateway's permitted files
  install    Preview or install an exported bundle on THIS Linux/OpenWrt host
  uninstall  Preview or remove THIS exported instance; data kept by default
  status     Read THIS installed Linux node's status

Use COMMAND --help for arguments. Python 3 is required on the controller.
SSH-WAN is experimental; LAN inventory and existing services are never adopted.
Private inputs and exports belong in .local/ssh-wan/. Never copy the whole bundle to cloud.
HELP
  exit 0
fi
python_command=${HA_WAN_PYTHON:-python3}
command -v "$python_command" >/dev/null || { printf 'ERROR: Python 3 is required (or set HA_WAN_PYTHON)\n' >&2; exit 2; }
exec "$python_command" "$ROOT/scripts/ssh_wan/main.py" "$@"
