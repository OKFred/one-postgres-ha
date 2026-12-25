#!/usr/bin/env bash
set -Eeuo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
WORK=$(mktemp -d)
trap 'rm -rf -- "$WORK"' EXIT
mkdir -p "$WORK/project/.local" "$WORK/bin"
cp "$ROOT/ops.sh" "$WORK/project/"
printf 'all: {}\n' >"$WORK/project/.local/inventory.yml"
cat >"$WORK/bin/docker" <<'MOCK'
#!/usr/bin/env bash
set -Eeuo pipefail
if [[ -n ${BOOTSTRAP_LOG:-} ]]; then
  printf '%s %s %s\n' "$1" "${2:-}" "${3:-}" >>"$BOOTSTRAP_LOG"
  if [[ "$1 ${2:-}" == 'image inspect' ]]; then [[ $3 == "${CACHED_IMAGE:-}" ]] || exit 1; fi
fi
if [[ $1 == run ]]; then printf '%s\0' "$@" >"$SETTINGS_ARGS"; fi
MOCK
chmod +x "$WORK/bin/docker"
export PATH="$WORK/bin:$PATH" SETTINGS_ARGS="$WORK/arguments"
unset HA_TOOLS_IMAGE HA_SSH_KEY HA_INVENTORY
settings="$WORK/project/.local/controller.env"
saved_image="registry.example.com/tools@sha256:$(printf 'a%.0s' {1..64})"
printf 'private-key-fixture\n' >"$WORK/key with spaces"
printf 'HA_TOOLS_IMAGE=%s\nHA_SSH_KEY=%s\n' "$saved_image" "$WORK/key with spaces" >"$settings"
bash "$WORK/project/ops.sh" status
mapfile -d '' args <"$SETTINGS_ARGS"
printf '%s\n' "${args[@]}" | grep -Fxq "$saved_image"
printf '%s\n' "${args[@]}" | grep -Fxq "type=bind,src=$WORK/key with spaces,dst=/ssh-key,readonly"

# Explicit environment settings win over the saved image/key.
printf 'other-key-fixture\n' >"$WORK/other-key"
HA_TOOLS_IMAGE=one-postgres-ha-tools:override HA_SSH_KEY="$WORK/other-key" bash "$WORK/project/ops.sh" status
mapfile -d '' args <"$SETTINGS_ARGS"
printf '%s\n' "${args[@]}" | grep -Fxq one-postgres-ha-tools:override
printf '%s\n' "${args[@]}" | grep -Fxq "type=bind,src=$WORK/other-key,dst=/ssh-key,readonly"

expect_rejection() {
  rm -f -- "$SETTINGS_ARGS"
  if bash "$WORK/project/ops.sh" status >"$WORK/output" 2>&1; then
    echo 'Unsafe controller settings were accepted' >&2
    exit 1
  fi
  [[ ! -e "$SETTINGS_ARGS" && ! -e "$WORK/executed" ]]
}

# Treat the file as data even when it contains shell substitutions or array keys.
printf 'HA_TOOLS_IMAGE=$(touch %s)\n' "$WORK/executed" >"$settings"
expect_rejection
printf '$(touch %s)=value\n' "$WORK/executed" >"$settings"
expect_rejection
printf 'HA_SSH_KEY=/$(touch %s)\n' "$WORK/executed" >"$settings"
expect_rejection
printf 'HA_TOOLS_IMAGE=namespace/tools@sha256:%s\n' "$(printf 'a%.0s' {1..64})" >"$settings"
expect_rejection
printf 'HA_TOOLS_IMAGE=%s\nHA_TOOLS_IMAGE=%s\n' "$saved_image" "$saved_image" >"$settings"
expect_rejection
printf '=invalid\n' >"$settings"
expect_rejection
printf 'HA_SSH_KEY=/a,readonly\n' >"$settings"
expect_rejection
rm -f -- "$settings"
printf 'HA_TOOLS_IMAGE=%s\n' "$saved_image" >"$WORK/linked-settings"
ln -s "$WORK/linked-settings" "$settings"
expect_rejection

rm -- "$settings"
printf 'HA_TOOLS_IMAGE=one-postgres-ha-tools:pg17.11\nHA_SSH_KEY=%s\n' "$WORK/other-key" >"$settings"
bash "$WORK/project/ops.sh" status 2>"$WORK/warning"
grep -Fq 'HA_TOOLS_IMAGE=one-postgres-ha-tools:pg17.12' "$WORK/warning"
HA_TOOLS_IMAGE=one-postgres-ha-tools:pg17.12 bash "$WORK/project/ops.sh" status 2>"$WORK/warning"
grep -Fzxq 'one-postgres-ha-tools:pg17.12' "$SETTINGS_ARGS"
grep -Fxq 'HA_TOOLS_IMAGE=one-postgres-ha-tools:pg17.11' "$settings"
[[ ! -s $WORK/warning ]]
echo 'PASS: persisted controller settings, explicit overrides and non-executable private config'

rm -- "$settings" "$WORK/project/.local/inventory.yml"
export BOOTSTRAP_PROJECT="$WORK/project" BOOTSTRAP_LOG="$WORK/docker.log" HA_DOWNLOAD_SOURCE=official
default_image=one-postgres-ha-tools:pg17.12
configure_fixture() {
  : >"$BOOTSTRAP_LOG"
  rm -f -- "$SETTINGS_ARGS"
  printf '%s\n' "$1" | script -qec 'bash "$BOOTSTRAP_PROJECT/ops.sh" configure' /dev/null >"$WORK/output" 2>&1
}

configure_fixture "$saved_image"
grep -Fq 'Enter to build' "$WORK/output"
[[ $(head -n1 "$BOOTSTRAP_LOG") == "image inspect $default_image" ]]
[[ $(grep -E '^(pull|build) ' "$BOOTSTRAP_LOG") == "pull $saved_image " ]]
grep -Fzxq "HA_CONFIGURE_TOOLS_IMAGE=$saved_image" "$SETTINGS_ARGS"

configure_fixture ''
[[ $(grep -E '^(pull|build) ' "$BOOTSTRAP_LOG") == 'build --pull=false --build-arg' ]]
grep -Fzxq "HA_CONFIGURE_TOOLS_IMAGE=$default_image" "$SETTINGS_ARGS"

CACHED_IMAGE=$default_image configure_fixture ''
if grep -Eq '^(pull|build) ' "$BOOTSTRAP_LOG" || grep -Fq 'Enter to build' "$WORK/output"; then exit 1; fi
grep -Fzxq "HA_CONFIGURE_TOOLS_IMAGE=$default_image" "$SETTINGS_ARGS"

HA_TOOLS_IMAGE=$saved_image configure_fixture ''
if grep -Fq 'Enter to build' "$WORK/output"; then exit 1; fi
[[ $(head -n1 "$BOOTSTRAP_LOG") == "image inspect $saved_image" ]]
grep -Fzxq "HA_CONFIGURE_TOOLS_IMAGE=$saved_image" "$SETTINGS_ARGS"

for invalid in 'registry.example.com/tools:latest' 'local-typo'; do
  if configure_fixture "$invalid"; then echo 'Invalid bootstrap image accepted' >&2; exit 1; fi
  [[ $(cat "$BOOTSTRAP_LOG") == "image inspect $default_image" && ! -e $SETTINGS_ARGS ]]
done
echo 'PASS: fresh configuration selects pinned tools before building, reuses cache and rejects invalid input'
