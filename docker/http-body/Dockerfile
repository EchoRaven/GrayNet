FROM rust:1.90-bookworm AS build
ARG REVISION=90ede307470dba98b4e184ad88d6f5aae8b0afd7
ADD https://codeload.github.com/hyperium/hyper/tar.gz/${REVISION} /tmp/hyper.tar.gz
RUN mkdir /hyper && tar -xzf /tmp/hyper.tar.gz --strip-components=1 -C /hyper
WORKDIR /pilot
COPY Cargo.toml Cargo.lock ./
COPY src src
RUN cargo build --release --locked

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends strace iproute2 \
    && apt-get clean
COPY --from=build /pilot/target/release/graynet-http-body /usr/local/bin/graynet-http-body
COPY --from=build /pilot/Cargo.lock /opt/Cargo.lock
ENTRYPOINT ["/usr/local/bin/graynet-http-body"]
