# A small SLURM cluster in one container, for the tests of the provider on a real SLURM: its
# controller, its accounting with MariaDB, two nodes of two cores, and OpenSSH for the login node.
# The tests log in as "user" with a key they generate (AUTHORIZED_KEY). Debian 12 has SLURM 22.05:
# the MariaDB of Debian 13 is too new for its slurmdbd.
FROM debian:bookworm-slim

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install --yes --no-install-recommends \
        slurm-wlm slurmdbd mariadb-server munge openssh-server procps python3 util-linux \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/sh user \
    && printf '%s\n' 'PasswordAuthentication no' 'KbdInteractiveAuthentication no' \
        'PermitRootLogin no' 'UsePAM yes' > /etc/ssh/sshd_config.d/tests.conf

COPY slurm.conf slurmdbd.conf cgroup.conf /etc/slurm/
COPY entrypoint.sh /entrypoint.sh
RUN chmod 600 /etc/slurm/slurmdbd.conf

EXPOSE 22
ENTRYPOINT ["/bin/sh", "/entrypoint.sh"]
