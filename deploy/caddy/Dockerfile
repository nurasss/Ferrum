# Ferrum для my-vps: один статический бинарник (rustls, без OpenSSL).
# Сборка из корня репозитория:
#     docker build -f deploy/caddy/Dockerfile -t ferrum-app:local .
#
# sqlx::migrate! и include_str!("../static/index.html") читают файлы
# во время компиляции, поэтому src, migrations и static нужны в builder.
FROM rust:1-slim-bookworm AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY src ./src
COPY migrations ./migrations
COPY static ./static
RUN cargo build --release --locked --bin postern-w0

FROM debian:bookworm-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /src/target/release/postern-w0 /usr/local/bin/postern-w0
# Слушает только сеть контейнера; наружу выходит через Caddy.
ENV HTTP_BIND=0.0.0.0:3000
EXPOSE 3000
ENTRYPOINT ["/usr/local/bin/postern-w0"]
