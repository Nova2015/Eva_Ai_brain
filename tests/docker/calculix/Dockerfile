# CI-only reference image for real CalculiX execution tests.
# The solver package version is fixed; the built image is identified by its
# immutable Docker image ID and passed to EVA's approval-bound execution path.
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install --yes --no-install-recommends calculix-ccx=2.21-1 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 1000 --no-create-home --shell /usr/sbin/nologin eva \
    && mkdir -p /work \
    && chown 1000:1000 /work

USER 1000:1000
WORKDIR /work

CMD ["ccx", "-i", "model"]
