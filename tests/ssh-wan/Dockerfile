# syntax=docker/dockerfile:1
ARG POSTGRES_BASE_IMAGE=postgres:17.12-bookworm@sha256:b05ed042e6779f57c6a9b67eb475035c254a7ac8b6dfb1280491aa5bd83da3b8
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
