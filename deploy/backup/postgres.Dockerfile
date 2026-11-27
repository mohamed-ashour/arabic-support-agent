FROM pgvector/pgvector:0.8.0-pg16

# The pgvector image omits the CA bundle; WAL-G needs it for GCS and OAuth TLS.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# WAL-G v3.0.8, PostgreSQL build for Ubuntu 22.04. The binary is pinned to
# GitHub's published SHA-256 and is checked before it enters the image.
ADD --checksum=sha256:b0df1b484035eb5f131db7bbd303d1a460391848fdcce34ba1e0a564cca493e9 \
    https://github.com/wal-g/wal-g/releases/download/v3.0.8/wal-g-pg-22.04-amd64.tar.gz \
    /tmp/wal-g.tar.gz
RUN tar -xzf /tmp/wal-g.tar.gz -C /usr/local/bin \
 && mv /usr/local/bin/wal-g-pg-22.04-amd64 /usr/local/bin/wal-g \
 && chmod 755 /usr/local/bin/wal-g \
 && rm /tmp/wal-g.tar.gz \
 && wal-g --version
