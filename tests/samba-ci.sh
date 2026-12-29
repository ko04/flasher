#!/bin/bash
# Disposable GitHub-hosted Ubuntu runner only.
set -euo pipefail
test "${GITHUB_ACTIONS:-}" = true
share=$(mktemp -d)
config=$(mktemp)
cat > "$config" <<CONF
[global]
interfaces = lo
bind interfaces only = yes
smb ports = 1445
server min protocol = SMB2
server signing = mandatory
passdb backend = tdbsam:$share-private.tdb
[fixture]
path = $share
read only = no
valid users = $USER
CONF
password=$(openssl rand -hex 20)
echo "::add-mask::$password"
printf '%s\n%s\n' "$password" "$password" | sudo smbpasswd -c "$config" -a -s "$USER"
sudo smbd -D -s "$config"
echo "FLASHER_TEST_SMB=smb://127.0.0.1:1445/fixture" >> "$GITHUB_ENV"
echo "FLASHER_SMB_USER=$USER" >> "$GITHUB_ENV"
echo "FLASHER_SMB_PASSWORD=$password" >> "$GITHUB_ENV"
