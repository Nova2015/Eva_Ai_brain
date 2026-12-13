# CI-only reference image for real Gmsh execution tests.
# Ubuntu base and Gmsh package are pinned; EVA still approves the immutable
# local Docker image ID at runtime and never pulls during execution.
FROM ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install --yes --no-install-recommends gmsh=4.12.1+ds1-1.1build2 \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /work \
    && chown 1000:1000 /work

USER 1000:1000
WORKDIR /work

CMD ["gmsh", "-version"]
