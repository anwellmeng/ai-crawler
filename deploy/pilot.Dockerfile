# The crawl image plus the isolation check, for the pilot's "pilot-check" job.
# The check is test code, so it stays out of the crawl image itself.
ARG BASE=author-crawler-crawl:dev
FROM ${BASE}
COPY tests/container /checks
