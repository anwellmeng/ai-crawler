# The backup job (src/author_crawler/web/backup.py): PostgreSQL's tools and that one
# file, none of the app. pg_dump refuses a newer server than itself, so this major
# version matches Neon's: raise the two together.
FROM postgres:18

RUN apt-get update \
 && apt-get install --yes --no-install-recommends python3 ca-certificates \
 && rm -rf /var/lib/apt/lists/*

COPY src/author_crawler/web/backup.py /app/backup.py

# Debian has a user "backup" already.
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin dumper
USER 10001

# Not the image's own start-up, which would set up a database server.
ENTRYPOINT []
CMD ["python3", "/app/backup.py"]
