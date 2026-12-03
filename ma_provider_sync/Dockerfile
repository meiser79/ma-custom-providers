# The Supervisor passes BUILD_ARCH (aarch64 or amd64).
ARG BUILD_ARCH=amd64
FROM ghcr.io/home-assistant/${BUILD_ARCH}-base:latest

RUN apk add --no-cache python3

WORKDIR /opt/provider_sync
COPY provider_sync.py merge_translations.py ./

ENTRYPOINT ["python3", "-u", "/opt/provider_sync/provider_sync.py"]
