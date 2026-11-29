#!/bin/sh
set -eu
umask 077
ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
fail() { printf 'ssh-wan SSH receiver: %s\n' "$1" >&2; exit 1; }
protected_file() {
  [ -f "$1" ] && [ ! -L "$1" ] && [ "$(stat -c '%u' "$1")" = "$2" ] && [ "$((0$(stat -c '%a' "$1") & 0022))" = 0 ] || fail 'Unowned or writable SSH receiver input'
}
mode=${1:---plan}
[ "$#" -le 1 ] || fail 'Use --plan, --apply, --check or --remove'
case "$mode" in --plan|--apply|--check|--remove) ;; *) fail 'Invalid operation' ;; esac
protected_file "$ROOT/ssh.vars" "$(id -u)"
# This root-validated configuration is generated at deployment time.
# shellcheck source=/dev/null
. "$ROOT/ssh.vars"
ACCOUNT_MARKER="pgha-wan-$INSTANCE-$NODE"
case "$INSTANCE:$NODE:$SSH_USER:$LOCAL_UID" in *[!a-zA-Z0-9_:-]*) fail 'Invalid generated identity' ;; esac
[ "$LOCAL_UID" -ge 1000 ] && [ "$LOCAL_UID" -le 65533 ] || fail 'Dedicated account must be non-root'
if [ "$mode" = --plan ]; then
  printf '{"instance":"%s","node":"%s","account":"%s","operation":"ssh-receiver-preview","modified":false}\n' "$INSTANCE" "$NODE" "$SSH_USER"
  exit 0
fi
[ "$(id -u)" = 0 ] || fail 'Run as root'
for tool in sshd ssh-keygen awk cmp mktemp stat; do command -v "$tool" >/dev/null || fail "Missing required tool: $tool"; done
if [ "$mode" = --apply ]; then
  for tool in openssl chpasswd; do command -v "$tool" >/dev/null || fail "Missing required account initialization tool: $tool"; done
fi
[ -f "$SSHD_CONFIG" ] && [ ! -L "$SSHD_CONFIG" ] && [ "$(stat -c '%u' "$SSHD_CONFIG")" = 0 ] || fail 'An existing root-owned OpenSSH configuration is required'
for file in "$ROOT/ssh.vars" "$ROOT/sshd.conf" "$ROOT/authorized-key-options.tsv" "$ROOT/ssh-server-install.sh"; do
  protected_file "$file" 0
done
case "$SERVER_ROOT" in "/etc/one-postgres-ha-wan/$INSTANCE/ssh-$NODE") ;; *) fail 'Invalid receiver installation path' ;; esac
for parent in /etc/one-postgres-ha-wan "/etc/one-postgres-ha-wan/$INSTANCE" "$SERVER_ROOT"; do
  [ ! -L "$parent" ] || fail 'Receiver installation path is a symlink'
done
lock=/var/lock/pgha-wan-sshd.lock
mkdir -p /var/lock
mkdir "$lock" 2>/dev/null || fail 'Another SSH configuration operation is active; inspect the protected lock'
work=$(mktemp -d /etc/ssh/.pgha-wan.XXXXXXXX)
server_changed=false
server_committed=false
restore_server_files() {
  [ "$server_changed" = true ] && [ "$server_committed" = false ] || return 0
  for file in sshd.conf authorized_keys; do
    if [ -f "$work/old-$file" ]; then cp -p "$work/old-$file" "$SERVER_ROOT/$file.restore"; mv -f -- "$SERVER_ROOT/$file.restore" "$SERVER_ROOT/$file"
    else rm -f -- "$SERVER_ROOT/$file"; fi
  done
  server_changed=false
}
cleanup() {
  restore_server_files
  for file in config original authorized_keys effective sshd.conf old-sshd.conf old-authorized_keys account-random account-hash account-shadow; do rm -f -- "$work/$file"; done
  rmdir -- "$work"; rmdir -- "$lock"
}
trap cleanup EXIT
original_hash=$(sha256sum "$SSHD_CONFIG")
original_mode=$(stat -c '%a' "$SSHD_CONFIG")
original_group=$(stat -c '%g' "$SSHD_CONFIG")
begin="# BEGIN $MARKER"
end="# END $MARKER"
strip_owned() {
  awk -v begin="$begin" -v end="$end" '
    $0==begin {if(active || found++) exit 3; active=1; next}
    $0==end {if(!active) exit 3; active=0; next}
    !active {print}
    END {if(active) exit 3}
  ' "$SSHD_CONFIG" >"$work/config" || fail 'Malformed owned SSH configuration block'
}
reload_sshd() {
  if command -v systemctl >/dev/null && systemctl cat ssh.service >/dev/null 2>&1; then systemctl reload ssh.service
  elif command -v systemctl >/dev/null && systemctl cat sshd.service >/dev/null 2>&1; then systemctl reload sshd.service
  elif [ -x /etc/init.d/sshd ]; then /etc/init.d/sshd reload
  else printf 'No supported OpenSSH reload service\n' >&2; return 1; fi
}
verify_account() {
  [ "$(id -u "$SSH_USER")" = "$LOCAL_UID" ] || fail 'Dedicated account UID differs'
  account_marker=$(awk -F: -v user="$SSH_USER" '$1==user {print $5}' /etc/passwd)
  [ "$account_marker" = "$ACCOUNT_MARKER" ] || fail 'Refusing to adopt an unrelated account'
}
account_needs_unlock() {
  set +x
  shadow_value=$(awk -F: -v user="$SSH_USER" '$1==user {print $2; found=1} END {if(!found) exit 1}' /etc/shadow) || fail 'Dedicated account has no shadow entry'
  case "$shadow_value" in '!'*|'*'*|'') return 0 ;; *) return 1 ;; esac
}
ensure_publickey_account() {
  # Unlock only after publickey-only Match restrictions have been activated.
  verify_account
  if account_needs_unlock; then
    set +x
    openssl rand -hex 32 >"$work/account-random" || fail 'Cannot generate a private random account secret'
    openssl passwd -6 -stdin <"$work/account-random" >"$work/account-hash" || fail 'Cannot hash the random account secret'
    account_hash=$(cat "$work/account-hash")
    case "$account_hash" in '$6$'*) ;; *) fail 'Expected a SHA-512 account hash' ;; esac
    printf '%s:%s\n' "$SSH_USER" "$account_hash" >"$work/account-shadow"
    chpasswd -e <"$work/account-shadow" || fail 'Cannot initialize the dedicated public-key account'
    unset account_hash shadow_value
    if account_needs_unlock; then fail 'Dedicated public-key account is still locked'; fi
    rm -f -- "$work/account-random" "$work/account-hash" "$work/account-shadow"
  fi
}
render_authorized() {
  printf '# %s\n' "$MARKER" >"$work/authorized_keys"
  while IFS="$(printf '\t')" read -r tunnel options; do
    case "$tunnel" in \#*|'') continue ;; *[!a-z0-9_-]*) fail 'Invalid generated authorization entry' ;; esac
    public="$ROOT/public-keys/$tunnel.pub"
    protected_file "$public" 0
    ssh-keygen -l -f "$public" >/dev/null || fail 'Invalid SSH public key'
    read -r key_type key_data _comment <"$public"
    [ "$key_type" = ssh-ed25519 ] || fail 'Only dedicated ed25519 public keys are allowed'
    case "$options" in restrict,port-forwarding,permit*) ;; *) fail 'Unrestricted public key was refused' ;; esac
    printf '%s %s %s %s:%s\n' "$options" "$key_type" "$key_data" "$MARKER" "$tunnel" >>"$work/authorized_keys"
  done <"$ROOT/authorized-key-options.tsv"
}
install_main_config() {
  [ "$(sha256sum "$SSHD_CONFIG")" = "$original_hash" ] || fail 'OpenSSH configuration changed concurrently; retry after reviewing it'
  cp -p "$SSHD_CONFIG" "$work/original"
  chmod "$original_mode" "$work/config"
  chown "0:$original_group" "$work/config"
  mv -f -- "$work/config" "$SSHD_CONFIG"
  installed_hash=$(sha256sum "$SSHD_CONFIG")
  if ! reload_sshd; then
    [ "$(sha256sum "$SSHD_CONFIG")" = "$installed_hash" ] || fail 'SSH reload failed and another editor changed the configuration; preserved it'
    mv -f -- "$work/original" "$SSHD_CONFIG"
    restore_server_files
    reload_sshd || true
    fail 'SSH reload failed; original configuration restored'
  fi
}
verify_effective() {
  sshd -t -f "$1" || fail 'Full SSH configuration failed validation'
  sshd -T -f "$1" -C "user=$SSH_USER,addr=127.0.0.1,host=localhost" >"$work/effective" || fail 'Cannot inspect effective SSH account restrictions'
  for expected in 'authenticationmethods publickey' 'passwordauthentication no' 'kbdinteractiveauthentication no' \
    'maxsessions 0' 'permittty no' 'allowagentforwarding no' 'x11forwarding no' 'permittunnel no' \
    'permituserrc no' 'allowstreamlocalforwarding no' 'allowtcpforwarding yes' 'gatewayports clientspecified'; do
    grep -Fx "$expected" "$work/effective" >/dev/null || fail 'Existing SSH policy conflicts with the dedicated forwarding restrictions'
  done
  grep -Fx "authorizedkeysfile $SERVER_ROOT/authorized_keys" "$work/effective" >/dev/null || fail 'Dedicated key file is not effective'
  for key in PermitOpen PermitListen; do
    expected=$(awk -v key="$key" 'tolower($1)==tolower(key) {$1=tolower($1); print}' "$ROOT/sshd.conf")
    grep -Fx "$expected" "$work/effective" >/dev/null || fail 'Existing SSH policy overrides the exact forwarding allowlist'
  done
}
if [ "$mode" = --check ]; then
  verify_account
  if account_needs_unlock; then fail 'Dedicated public-key account is locked; repeat the guarded installation'; fi
  [ -f "$SERVER_ROOT/.owner" ] && [ ! -L "$SERVER_ROOT/.owner" ] && [ "$(cat "$SERVER_ROOT/.owner")" = "$MARKER" ] || fail 'Receiver has no protected ownership receipt'
  cmp -s "$ROOT/sshd.conf" "$SERVER_ROOT/sshd.conf" || fail 'Installed forwarding policy differs'
  render_authorized
  [ -f "$SERVER_ROOT/authorized_keys" ] && [ ! -L "$SERVER_ROOT/authorized_keys" ] || fail 'Dedicated authorization file is missing'
  cmp -s "$work/authorized_keys" "$SERVER_ROOT/authorized_keys" || fail 'Installed public-key authorization differs'
  grep -Fx "$begin" "$SSHD_CONFIG" >/dev/null || fail 'Dedicated SSH configuration include is missing'
  verify_effective "$SSHD_CONFIG"
  printf '{"instance":"%s","node":"%s","ssh_receiver":"verified"}\n' "$INSTANCE" "$NODE"
  exit 0
fi
if [ -e "$SERVER_ROOT" ]; then
  [ -d "$SERVER_ROOT" ] && [ -f "$SERVER_ROOT/.owner" ] && [ ! -L "$SERVER_ROOT/.owner" ] && [ "$(cat "$SERVER_ROOT/.owner")" = "$MARKER" ] || fail 'Unowned receiver installation directory'
elif [ "$mode" = --remove ]; then
  grep -Fx "$begin" "$SSHD_CONFIG" >/dev/null && fail 'SSH include exists without its protected receiver receipt'
  printf '{"instance":"%s","node":"%s","ssh_receiver":"absent"}\n' "$INSTANCE" "$NODE"
  exit 0
fi
strip_owned
if [ "$mode" = --remove ]; then
  if id "$SSH_USER" >/dev/null 2>&1; then
    verify_account
    # Every process under this marker-owned UID belongs to this instance.
    pkill -TERM -u "$LOCAL_UID" 2>/dev/null || true
    attempts=0
    while pgrep -u "$LOCAL_UID" >/dev/null 2>&1; do
      [ "$attempts" -lt 10 ] || fail 'Dedicated SSH processes did not stop; receiver policy was retained'
      attempts=$((attempts + 1)); sleep 1
    done
  fi
  sshd -t -f "$work/config" || fail 'Removing the owned include would invalidate existing SSH configuration'
  install_main_config
  for file in authorized_keys sshd.conf .owner; do
    [ ! -L "$SERVER_ROOT/$file" ] || fail 'Unsafe receiver file'
    rm -f -- "$SERVER_ROOT/$file"
  done
  rmdir "$SERVER_ROOT" || fail 'Unknown receiver files remain; preserved them'
  retained=true
  if [ ! -e "/etc/init.d/$GATEWAY_SERVICE-ssh" ] && ! pgrep -u "$LOCAL_UID" >/dev/null 2>&1 && id "$SSH_USER" >/dev/null 2>&1; then
    verify_account
    if command -v userdel >/dev/null; then userdel "$SSH_USER"; else deluser "$SSH_USER"; fi
    if command -v groupdel >/dev/null; then groupdel "$SSH_USER" 2>/dev/null || true; else delgroup "$SSH_USER" 2>/dev/null || true; fi
    retained=false
  fi
  printf '{"instance":"%s","node":"%s","removed":"owned-SSH-authorization","dedicated_account_retained":%s}\n' "$INSTANCE" "$NODE" "$retained"
  exit 0
fi
mkdir -p "$SERVER_ROOT"
chmod 755 /etc/one-postgres-ha-wan "/etc/one-postgres-ha-wan/$INSTANCE" "$SERVER_ROOT"
printf '%s\n' "$MARKER" >"$SERVER_ROOT/.owner"
chmod 600 "$SERVER_ROOT/.owner"
if id "$SSH_USER" >/dev/null 2>&1; then
  verify_account
elif command -v useradd >/dev/null; then
  if awk -F: -v uid="$LOCAL_UID" '$3==uid {found=1} END {exit !found}' /etc/passwd; then fail 'Dedicated UID is already assigned'; fi
  useradd --system --uid "$LOCAL_UID" --no-create-home --home-dir /var/empty --shell /bin/false --comment "$ACCOUNT_MARKER" "$SSH_USER"
elif command -v adduser >/dev/null && command -v addgroup >/dev/null; then
  command -v delgroup >/dev/null || fail 'BusyBox delgroup is required for safe account-creation retries'
  if awk -F: -v uid="$LOCAL_UID" '$3==uid {found=1} END {exit !found}' /etc/passwd; then fail 'Dedicated UID is already assigned'; fi
  if awk -F: -v name="$SSH_USER" -v gid="$LOCAL_UID" '$1==name || $3==gid {found=1} END {exit !found}' /etc/group; then fail 'An unrelated group already uses the dedicated name or GID'; fi
  addgroup -g "$LOCAL_UID" "$SSH_USER"
  if ! adduser -D -H -s /bin/false -h /var/empty -g "$ACCOUNT_MARKER" -G "$SSH_USER" -u "$LOCAL_UID" "$SSH_USER"; then
    if ! id "$SSH_USER" >/dev/null 2>&1 && awk -F: -v name="$SSH_USER" -v gid="$LOCAL_UID" '$1==name && $3==gid && $4=="" {found=1} END {exit !found}' /etc/group && ! awk -F: -v gid="$LOCAL_UID" '$4==gid {found=1} END {exit !found}' /etc/passwd; then
      delgroup "$SSH_USER" || fail 'Account creation failed; its new group needs manual inspection'
    fi
    fail 'Dedicated account creation failed; only its newly-created unused group was eligible for removal'
  fi
else fail 'Prepare the dedicated account first; packages are not changed automatically'; fi
render_authorized
# Validate the candidate include before changing an installed receiver's policy.
cp "$ROOT/sshd.conf" "$work/sshd.conf"
printf '%s\nMatch all\nInclude %s/sshd.conf\n%s\n' "$begin" "$work" "$end" >>"$work/config"
verify_effective "$work/config"
for file in sshd.conf authorized_keys; do
  [ ! -L "$SERVER_ROOT/$file" ] && [ ! -L "$SERVER_ROOT/$file.new" ] || fail 'Unsafe installed receiver file'
  [ ! -f "$SERVER_ROOT/$file" ] || cp -p "$SERVER_ROOT/$file" "$work/old-$file"
done
server_changed=true
cp "$work/sshd.conf" "$SERVER_ROOT/sshd.conf.new"
chmod 600 "$SERVER_ROOT/sshd.conf.new"
mv -f -- "$SERVER_ROOT/sshd.conf.new" "$SERVER_ROOT/sshd.conf"
cp "$work/authorized_keys" "$SERVER_ROOT/authorized_keys.new"
chmod 644 "$SERVER_ROOT/authorized_keys.new"
mv -f -- "$SERVER_ROOT/authorized_keys.new" "$SERVER_ROOT/authorized_keys"
strip_owned
printf '%s\nMatch all\nInclude %s/sshd.conf\n%s\n' "$begin" "$SERVER_ROOT" "$end" >>"$work/config"
verify_effective "$work/config"
install_main_config
server_committed=true
ensure_publickey_account
printf '{"instance":"%s","node":"%s","operation":"ssh-receiver-installed"}\n' "$INSTANCE" "$NODE"
