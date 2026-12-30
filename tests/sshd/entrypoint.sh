#!/bin/sh
# Install the tests' key for "user", the password and the code of the others, make the host keys, then start systemd, which runs sshd.
set -eu
umask 077
mkdir -p /home/user/.ssh
printf '%s\n' "$AUTHORIZED_KEY" > /home/user/.ssh/authorized_keys
chown -R user:user /home/user/.ssh
printf 'typed:%s\ncoded:%s\n' "$LOGIN_PASSWORD" "$LOGIN_PASSWORD" | chpasswd
# a secret, then a code that works once: the tests need no clock
printf 'JBSWY3DPEHPK3PXP\n" TOTP_AUTH\n%s\n' "$LOGIN_CODE" > /home/coded/.google_authenticator
chown coded:coded /home/coded/.google_authenticator
chmod 400 /home/coded/.google_authenticator
ssh-keygen -A
exec /sbin/init
