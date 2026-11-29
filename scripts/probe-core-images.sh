#!/usr/bin/env bash
# Sourced by configure.sh after SSH host verification.
# shellcheck disable=SC2154  # The wizard supplies the selected nodes and SSH user.
probe_core_images() (
  local namespace=$1 voter ip service pinned ref result failed=0
  local inspect='timeout -k 2 10 docker manifest inspect "$ref"'
  # shellcheck source=../config/versions.env
  source "$ROOT/config/versions.env" || return 1
  [[ $user == root ]] || inspect="sudo -n -H $inspect"
  for voter in "${voter_numbers[@]}"; do
    ip=${nodes[voter - 1]}
    for service in etcd haproxy; do
      case $service in
        etcd) pinned=$ETCD_IMAGE ;;
        haproxy) pinned=$HAPROXY_IMAGE ;;
      esac
      if [[ -n $namespace ]]; then
        ref="$namespace/$service@${pinned##*@}"
      else
        ref=$pinned
      fi
      # Send the reference as stdin data. SSH executes only the fixed command.
      if timeout -k 2 22 "${SSH[@]}" "$user@$ip" "IFS= read -r ref && $inspect" \
          <<<"$ref" >/dev/null 2>&1; then
        result='OK'
      else
        result='unavailable / 未通过'
        failed=1
      fi
      printf '  %s  %s  %s  %s\n' "$ip" "${namespace:-upstream}" "$service" "$result" >&2
    done
  done
  return "$failed"
)
