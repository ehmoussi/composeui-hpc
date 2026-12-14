#!/bin/sh
# Install the tests' key for "user", make the host keys, then start systemd, which runs sshd.
set -eu
umask 077
mkdir -p /home/user/.ssh
printf '%s\n' "$AUTHORIZED_KEY" > /home/user/.ssh/authorized_keys
chown -R user:user /home/user/.ssh
ssh-keygen -A
exec /sbin/init
