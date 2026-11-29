# syntax=docker/dockerfile:1
ARG POSTGRES_BASE_IMAGE=postgres:17.11-bookworm@sha256:858bb5e98eed02eb8cafbcdc007f9a65d1b613972028944a8ec2133ccaf80d27
FROM ${POSTGRES_BASE_IMAGE}
ARG DOWNLOAD_SOURCE=official
COPY --chmod=0555 images/postgres/source-profiles.sh /usr/local/bin/ha-source-profiles
RUN /usr/local/bin/ha-source-profiles --apply "$DOWNLOAD_SOURCE" \
    && apt-get update && apt-get install -y --no-install-recommends \
      openssh-server openssh-client python3 curl iproute2 iptables nftables util-linux procps passwd ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /run/sshd
ENTRYPOINT []
CMD ["sleep", "infinity"]
