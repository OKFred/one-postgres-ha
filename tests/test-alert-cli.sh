#!/usr/bin/env bash
set -Eeuo pipefail
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cp "$(dirname "$0")/../ops.sh" "$work/"
cd "$work"
mkdir bin
export PATH="$work/bin:$PATH" HA_DOWNLOAD_SOURCE=official
unset HA_INVENTORY HA_SSH_KEY HA_TOOLS_IMAGE
cat >bin/docker <<'MOCK'
#!/usr/bin/env bash
set -eu
case $1 in
  image) exit 0 ;;
  run) printf '%s\n' "$@" >args ;;
  *) exit 2 ;;
esac
MOCK
chmod +x bin/docker
reject() {
  if bash ops.sh "$@" </dev/null >output 2>&1; then
    echo 'Unsafe alerts invocation unexpectedly succeeded' >&2
    exit 1
  fi
}
reject alerts configure
reject alerts init extra
reject alerts anything
reject --inventory /other alerts init
reject alerts preview
reject alerts run
reject alerts check
bash ops.sh alerts init
[[ $(stat -c %a .local/alerts) == 700 ]]
for action in init check status log test; do
  bash ops.sh alerts "$action"
  grep -Fxq "type=bind,src=$work/.local/alerts,dst=/workspace/.local/alerts" args
  grep -Fxq 'scripts/alerts/main.py' args
  [[ $(tail -n1 args) == "$action" ]]
  if grep -Eq 'dst=/workspace$|inventory.yml|ssh-key|known_hosts|docker.sock' args; then exit 1; fi
  if [[ $action != test ]]; then grep -Fxq none args; fi
done
printf 'fixture\n' >.local/inventory.yml
reject alerts run
printf 'fixture\n' >.local/known_hosts
printf 'fixture\n' >.local/identity
mkdir -p .local/secrets
printf 'fixture\n' >.local/secrets/ssh-password
bash ops.sh alerts preview
grep -Fq 'dst=/workspace/.local/secrets/ssh-password,readonly' args
if grep -Fq 'dst=/workspace/.local/secrets,readonly' args; then exit 1; fi
for action in preview run; do
  HA_SSH_KEY="$work/.local/identity" bash ops.sh alerts "$action"
  grep -Fq 'StrictHostKeyChecking=yes' args
  grep -Fq 'dst=/inventory.yml,readonly' args
  grep -Fq 'dst=/ssh-key,readonly' args
  if grep -Fq 'ssh-password' args; then exit 1; fi
  grep -Fq 'dst=/workspace/scripts/alerts,readonly' args
  [[ $(tail -n1 args) == "$action" ]]
done
rmdir .local/alerts
ln -s .. .local/alerts
reject alerts init
echo 'PASS: alerts routing, controller mounts, private directory and host checks'
