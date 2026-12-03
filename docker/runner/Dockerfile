# Root runner for hosts without sudo: run with --privileged --pid host --network host,
# the Docker socket, /var/run/netns, and the checkout mounted at its host path.
FROM python:3.12-slim-bookworm
ARG CLAB_VERSION=0.71.1
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl git iproute2 ethtool util-linux procps \
    && curl -fsSL "https://download.docker.com/linux/static/stable/x86_64/docker-27.3.1.tgz" \
        | tar -xz -C /usr/local/bin --strip-components=1 docker/docker \
    && curl -fsSL -o /tmp/clab.deb \
        "https://github.com/srl-labs/containerlab/releases/download/v${CLAB_VERSION}/containerlab_${CLAB_VERSION}_linux_amd64.deb" \
    && dpkg -i /tmp/clab.deb && rm /tmp/clab.deb \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "PyYAML>=6.0,<7" "pydantic>=2.12,<3" \
    && containerlab version && docker --version
ENV DOCKER_API_VERSION=1.41
COPY containerlab-shim /usr/local/sbin/containerlab
RUN chmod 755 /usr/local/sbin/containerlab
RUN git config --system --add safe.directory "*"
