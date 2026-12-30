# A plain Linux machine for the end-to-end tests: OpenSSH, the tools of Test connection, Python
# and Open MPI, with systemd as on a server, so that `systemd-run --user` caps a run's memory.
# The tests log in as "user" with a key they generate (AUTHORIZED_KEY). "typed" asks for a password
# (LOGIN_PASSWORD), and "coded" for the same password, then for a one-time code (LOGIN_CODE).
# BASE picks the system:
# Debian has GNU's coreutils and Open MPI 4; Ubuntu 26.04 has uutils' and Open MPI 5.
ARG BASE=debian:bookworm-slim
FROM ${BASE}

RUN apt-get update \
    && apt-get install --yes --no-install-recommends \
        openssh-server procps util-linux coreutils tar python3 openmpi-bin \
        systemd systemd-sysv dbus dbus-user-session libpam-systemd libpam-google-authenticator \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/sh user \
    && useradd --create-home --shell /bin/sh typed \
    && useradd --create-home --shell /bin/sh coded \
    && printf '%s\n' 'PasswordAuthentication no' 'KbdInteractiveAuthentication no' \
        'PermitRootLogin no' 'UsePAM yes' \
        'Match User typed' 'PasswordAuthentication yes' \
        'Match User coded' 'KbdInteractiveAuthentication yes' > /etc/ssh/sshd_config.d/tests.conf \
    # an account without a code of its own logs in without one
    && sed -i '/@include common-auth/a auth required pam_google_authenticator.so nullok' \
        /etc/pam.d/sshd \
    # the user's systemd starts at boot, as for a user who keeps services running
    && mkdir -p /var/lib/systemd/linger && touch /var/lib/systemd/linger/user \
    && systemctl enable ssh.service \
    # a container has no console to log in on; and the privileged container shares the
    # computer's kernel, whose settings, modules and devices are the computer's, not the image's
    && systemctl mask getty.target console-getty.service \
        systemd-sysctl.service systemd-binfmt.service systemd-modules-load.service \
        systemd-udevd.service systemd-udev-trigger.service \
    # a run outlives the login that started it: systemd's default, kept whatever the image says
    && mkdir -p /etc/systemd/logind.conf.d \
    && printf '[Login]\nKillUserProcesses=no\n' > /etc/systemd/logind.conf.d/runs.conf

COPY entrypoint.sh /entrypoint.sh

EXPOSE 22
STOPSIGNAL SIGRTMIN+3
ENTRYPOINT ["/bin/sh", "/entrypoint.sh"]
