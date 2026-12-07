#!/usr/bin/env bash
# Installer regression checks; no root privileges or running systemd required.
set -euo pipefail

repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
test_dir="$(mktemp -d)"
trap 'rm -rf "$test_dir"' EXIT
export CONFIG_PATH="$test_dir/exporter.env"
export SYSTEMD_PATH="$test_dir/units/3x-ui-exporter.service"
export BIN_DIR="$test_dir/bin"
export TEST_CALLS="$test_dir/calls"
mkdir -p "$BIN_DIR"
export TEST_REAL_CHMOD="$(command -v chmod)"

cat > "$BIN_DIR/systemctl" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$TEST_CALLS"
if [[ "$1" == "${TEST_SYSTEMCTL_FAIL:-}" ]]; then
  exit 1
fi
if [[ "$1" == show && "$2" == --property=ActiveState ]]; then
  printf '%s\n' "${TEST_SYNC_STATE:-inactive}"
fi
EOF
cat > "$BIN_DIR/getent" <<'EOF'
#!/usr/bin/env bash
exit 1
EOF
cat > "$BIN_DIR/groupadd" <<'EOF'
#!/usr/bin/env bash
printf 'groupadd %s\n' "$*" >> "$TEST_CALLS"
EOF
cat > "$BIN_DIR/chmod" <<'EOF'
#!/usr/bin/env bash
# A regression in the writer must fail this test, never chmod the host device.
for path in "$@"; do
  if [[ -L "$path" && "$(readlink "$path")" == /dev/null ]]; then
    printf 'Refusing chmod through /dev/null mask: %s\n' "$path" >&2
    exit 1
  fi
done
exec "$TEST_REAL_CHMOD" "$@"
EOF
chmod +x "$BIN_DIR/systemctl" "$BIN_DIR/getent" "$BIN_DIR/groupadd" "$BIN_DIR/chmod"
export PATH="$BIN_DIR:$PATH"
# shellcheck source=../install.sh
source "$repo_dir/install.sh"
TLS_RUNTIME_DIR="$test_dir/runtime"

assert_contains() {
  if ! grep -Fq -- "$2" "$1"; then
    printf 'Missing expected setting in %s: %s\n' "$1" "$2" >&2
    exit 1
  fi
}

# Migrate a previous installation without rewriting its environment file.
# Spaces and systemd specifier characters in source paths must remain literal.
cat > "$CONFIG_PATH" <<'EOF'
TLS_CERT_SOURCE=/root/cert/example domain%/fullchain.pem
TLS_KEY_SOURCE=/root/cert/example domain%/privkey.pem
WEB_TLS_CERT_FILE=/run/credentials/3x-ui-exporter.service/tls-cert
WEB_TLS_KEY_FILE=/run/credentials/3x-ui-exporter.service/tls-key
XUI_API_TOKEN=fictional-test-token
EOF
cp "$CONFIG_PATH" "$test_dir/previous.env"
create_or_update_systemd
cmp "$CONFIG_PATH" "$test_dir/previous.env"
assert_contains "$SYSTEMD_PATH" 'DynamicUser=yes'
assert_contains "$SYSTEMD_PATH" 'SupplementaryGroups=xui-exporter-tls'
assert_contains "$SYSTEMD_PATH" 'Requires=3x-ui-exporter-tls-sync.service'
assert_contains "$SYSTEMD_PATH" '--web.tls-cert-file=/run/3x-ui-exporter-tls/cert --web.tls-key-file=/run/3x-ui-exporter-tls/key'
sync_unit="$(dirname "$SYSTEMD_PATH")/$TLS_SYNC_SERVICE"
timer_unit="$(dirname "$SYSTEMD_PATH")/$TLS_SYNC_TIMER"
assert_contains "$sync_unit" 'LoadCredential=tls-cert:/root/cert/example domain%%/fullchain.pem'
assert_contains "$sync_unit" 'LoadCredential=tls-key:/root/cert/example domain%%/privkey.pem'
assert_contains "$sync_unit" 'RuntimeDirectoryMode=0750'
assert_contains "$sync_unit" 'RuntimeDirectoryPreserve=yes'
assert_contains "$timer_unit" 'PartOf=3x-ui-exporter.service'
assert_contains "$timer_unit" 'OnUnitInactiveSec=1min'
assert_contains "$TEST_CALLS" 'groupadd --system xui-exporter-tls'

# systemd-analyze searches its unit path for dependencies of the generated
# units. Supply only the local units needed by this test so host units cannot
# add unrelated diagnostics. Treat diagnostics as failures even when verify
# exits successfully, so an invalid EnvironmentFile cannot slip through.
if command -v systemd-analyze >/dev/null 2>&1; then
  unit_dir="$(dirname "$SYSTEMD_PATH")"
  for unit in sysinit.target basic.target shutdown.target network.target; do
    cat > "$unit_dir/$unit" <<EOF
[Unit]
Description=Test stub for ${unit}
DefaultDependencies=no
EOF
  done
  printf '#!/bin/sh\nexit 0\n' > "$BIN_PATH"
  chmod +x "$BIN_PATH"
  printf '[Service]\nExecStart=/bin/true\n' > "$(dirname "$SYSTEMD_PATH")/x-ui.service"
  SYSTEMD_UNIT_PATH="$unit_dir" systemd-analyze verify "$SYSTEMD_PATH" "$sync_unit" "$timer_unit" > "$test_dir/verify.log" 2>&1
  if [[ -s "$test_dir/verify.log" ]]; then
    cat "$test_dir/verify.log" >&2
    exit 1
  fi

  cp "$SYSTEMD_PATH" "$test_dir/valid.service"
  sed 's|^EnvironmentFile=.*|EnvironmentFile=relative-invalid.env|' "$SYSTEMD_PATH" > "$test_dir/malformed.service"
  cp "$test_dir/malformed.service" "$SYSTEMD_PATH"
  if SYSTEMD_UNIT_PATH="$unit_dir" systemd-analyze verify "$SYSTEMD_PATH" "$sync_unit" "$timer_unit" > "$test_dir/malformed-verify.log" 2>&1 && [[ ! -s "$test_dir/malformed-verify.log" ]]; then
    printf 'systemd-analyze accepted an invalid relative EnvironmentFile without diagnostics\n' >&2
    exit 1
  fi
  mv "$test_dir/valid.service" "$SYSTEMD_PATH"
fi

# Rollback restores every unit byte-for-byte, including helper source paths.
cp "$SYSTEMD_PATH" "$test_dir/main.previous"
cp "$sync_unit" "$test_dir/sync.previous"
cp "$timer_unit" "$test_dir/timer.previous"
backup_systemd_units
printf 'broken main\n' > "$SYSTEMD_PATH"
printf 'broken helper\n' > "$sync_unit"
printf 'broken timer\n' > "$timer_unit"
rollback_update
cmp "$SYSTEMD_PATH" "$test_dir/main.previous"
cmp "$sync_unit" "$test_dir/sync.previous"
cmp "$timer_unit" "$test_dir/timer.previous"
assert_contains "$TEST_CALLS" 'stop 3x-ui-exporter-tls-sync.timer'
cmp "$CONFIG_PATH" "$test_dir/previous.env"

# Failed stop/cleanup must keep the helper and timer, and report failure.
export TEST_SYNC_STATE=failed
for failure in stop reset-failed clean; do
  export TEST_SYSTEMCTL_FAIL="$failure"
  if remove_tls_sync > "$test_dir/cleanup.log" 2>&1; then
    printf 'Cleanup unexpectedly succeeded after %s failure\n' "$failure" >&2
    exit 1
  fi
  [[ -f "$sync_unit" && -f "$timer_unit" ]]
  assert_contains "$test_dir/cleanup.log" 'preserved'
done
unset TEST_SYSTEMCTL_FAIL
unset TEST_SYNC_STATE

# A rollback of the first migration removes units that did not exist before it.
remove_tls_sync
printf '[Service]\nExecStart=/bin/true\n' > "$SYSTEMD_PATH"
cp "$SYSTEMD_PATH" "$test_dir/legacy.previous"
backup_systemd_units
create_or_update_systemd
rollback_update
[[ ! -e "$sync_unit" && ! -e "$timer_unit" ]]
cmp "$SYSTEMD_PATH" "$test_dir/legacy.previous"

# The successful update path discards backups without restarting services.
backup_systemd_units
saved_backup="$_UPDATE_BACKUP_DIR"
_UPDATE_OK=1
rollback_update
[[ ! -e "$saved_backup" ]]
_UPDATE_OK=0

# Re-create helpers so disabling TLS exercises real removal rather than a no-op.
create_or_update_systemd

# Masks are links, not missing files. Writing units must preserve them, and
# rollback must restore their link identity without opening/chmod'ing the target.
rm -f "$timer_unit"
ln -s /dev/null "$timer_unit"
backup_systemd_units
[[ -L "$_UPDATE_BACKUP_DIR/$TLS_SYNC_TIMER" ]]
[[ "$(readlink "$_UPDATE_BACKUP_DIR/$TLS_SYNC_TIMER")" == /dev/null ]]
create_or_update_systemd
[[ -L "$timer_unit" && "$(readlink "$timer_unit")" == /dev/null ]]
rm "$timer_unit"
printf 'replaced mask\n' > "$timer_unit"
rollback_update
[[ -L "$timer_unit" && "$(readlink "$timer_unit")" == /dev/null ]]

# Masked required services must be rejected before changing the installation.
for required_unit in "$SYSTEMD_PATH" "$sync_unit"; do
  cp -p "$required_unit" "$test_dir/required.previous"
  rm "$required_unit"
  ln -s /dev/null "$required_unit"
  if do_update v-test > "$test_dir/mask.log" 2>&1; then
    printf 'Update unexpectedly accepted a masked required service\n' >&2
    exit 1
  fi
  assert_contains "$test_dir/mask.log" 'is masked'
  [[ -L "$required_unit" && "$(readlink "$required_unit")" == /dev/null ]]
  rm "$required_unit"
  cp -p "$test_dir/required.previous" "$required_unit"
done

# Even a direct rollback with three original masks must retain all masks and
# avoid restarting the intentionally masked exporter.
for unit in "$SYSTEMD_PATH" "$sync_unit"; do
  rm "$unit"
  ln -s /dev/null "$unit"
done
backup_systemd_units
for unit in "$SYSTEMD_PATH" "$sync_unit" "$timer_unit"; do
  rm "$unit"
  printf 'new unit\n' > "$unit"
done
restarts_before="$(grep -c '^restart ' "$TEST_CALLS" || true)"
rollback_update
[[ "$(grep -c '^restart ' "$TEST_CALLS" || true)" == "$restarts_before" ]]
for unit in "$SYSTEMD_PATH" "$sync_unit" "$timer_unit"; do
  [[ -L "$unit" && "$(readlink "$unit")" == /dev/null ]]
  rm "$unit"
done
create_or_update_systemd

# Non-mask symlinks, including dangling links, are preserved without opening
# their targets; snapshot/restore retains their link text as well.
printf 'target contents\n' > "$test_dir/target"
ln -s "$test_dir/target" "$test_dir/linked-unit"
if write_systemd_unit "$test_dir/linked-unit" <<< 'new contents' 2>/dev/null; then
  exit 1
fi
assert_contains "$test_dir/target" 'target contents'
rm "$timer_unit"
ln -s ../missing-unit "$timer_unit"
backup_systemd_units
rm "$timer_unit"
printf 'temporary unit\n' > "$timer_unit"
rollback_update
[[ -L "$timer_unit" && "$(readlink "$timer_unit")" == ../missing-unit ]]
rm "$timer_unit"
create_or_update_systemd

# systemd considers empty unit files masks too; preserve their file type and
# contents through generation and rollback, and reject an empty required unit.
: > "$timer_unit"
backup_systemd_units
create_or_update_systemd
[[ -f "$timer_unit" && ! -s "$timer_unit" && ! -L "$timer_unit" ]]
printf 'temporary replacement\n' > "$timer_unit"
rollback_update
[[ -f "$timer_unit" && ! -s "$timer_unit" && ! -L "$timer_unit" ]]
cp "$SYSTEMD_PATH" "$test_dir/main.before-empty-mask"
: > "$SYSTEMD_PATH"
if do_update v-test > "$test_dir/empty-mask.log" 2>&1; then
  exit 1
fi
assert_contains "$test_dir/empty-mask.log" 'is masked'
[[ ! -s "$SYSTEMD_PATH" ]]
rm "$SYSTEMD_PATH" "$timer_unit"
cp "$test_dir/main.before-empty-mask" "$SYSTEMD_PATH"
create_or_update_systemd

# Removing TLS must remove the timer, helper, and retained runtime directory.
printf 'XUI_API_TOKEN=fictional-test-token\n' > "$CONFIG_PATH"
create_or_update_systemd
[[ ! -e "$sync_unit" && ! -e "$timer_unit" ]]
! grep -Eq 'tls-sync|SupplementaryGroups|web.tls-' "$SYSTEMD_PATH"
assert_contains "$TEST_CALLS" 'stop 3x-ui-exporter-tls-sync.service'
assert_contains "$TEST_CALLS" 'reset-failed 3x-ui-exporter-tls-sync.service'
assert_contains "$TEST_CALLS" 'clean --what=runtime 3x-ui-exporter-tls-sync.service'

# Reject line injection and correctly escape literal path characters.
[[ "$(systemd_quote '/root/a"b\c%d')" == '"/root/a\"b\\c%%d"' ]]
if (systemd_quote $'/root/cert\nUser=root' >/dev/null 2>&1); then
  printf 'systemd_quote accepted a newline\n' >&2
  exit 1
fi
printf 'Installer regression checks passed.\n'
