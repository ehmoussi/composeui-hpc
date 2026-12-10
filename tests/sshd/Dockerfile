# A plain Linux machine for the end-to-end tests: OpenSSH, the tools of Test connection, Python
# and Open MPI. The tests log in as "user" with a key they generate (AUTHORIZED_KEY). BASE picks
# the system: Debian has GNU's coreutils and Open MPI 4; Ubuntu 26.04 has uutils' and Open MPI 5.
ARG BASE=debian:bookworm-slim
FROM ${BASE}

RUN apt-get update \
    && apt-get install --yes --no-install-recommends \
        openssh-server procps util-linux coreutils tar python3 openmpi-bin \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/sh user \
    && mkdir -p /run/sshd \
    && printf '%s\n' 'PasswordAuthentication no' 'KbdInteractiveAuthentication no' \
        'PermitRootLogin no' > /etc/ssh/sshd_config.d/tests.conf

COPY entrypoint.sh /entrypoint.sh

EXPOSE 22
ENTRYPOINT ["/bin/sh", "/entrypoint.sh"]
