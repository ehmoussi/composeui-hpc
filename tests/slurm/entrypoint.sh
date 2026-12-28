#!/bin/sh
# Install the tests' key for "user", then start each daemon of the cluster, and sshd once the two
# nodes are ready: the tests wait for a login.
set -eu
(
  umask 077
  mkdir -p /home/user/.ssh
  printf '%s\n' "$AUTHORIZED_KEY" > /home/user/.ssh/authorized_keys
  chown -R user:user /home/user/.ssh
)
mkdir -p /run/munge /run/mysqld /run/sshd /var/log/munge \
  /var/lib/slurmctld /var/lib/slurmd-n1 /var/lib/slurmd-n2
chown munge: /run/munge /var/log/munge
chown mysql: /run/mysqld
runuser -u munge -- munged
mariadbd-safe >/dev/null 2>&1 &
until mariadb -e 'select 1' >/dev/null 2>&1; do sleep 0.2; done
mariadb -e "create user if not exists slurm@localhost identified by 'slurm';
  grant all on slurm_acct.* to slurm@localhost"
slurmdbd
until sacctmgr -n show cluster >/dev/null 2>&1; do sleep 0.2; done
sacctmgr -i add cluster tests
sacctmgr -i add account project
sacctmgr -i add user user account=project
slurmctld
until sinfo >/dev/null 2>&1; do sleep 0.2; done
slurmd -N n1
slurmd -N n2
until [ "$(sinfo -h -t idle -o %D)" = 2 ]; do sleep 0.2; done
ssh-keygen -A
exec /usr/sbin/sshd -D
