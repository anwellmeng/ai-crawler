# The crawl worker image. It opens pages written by strangers, so it runs as a
# non-root user, and Chromium keeps its own sandbox on (browser.isolate()).
# That sandbox needs user namespaces, which Docker's default seccomp profile
# blocks: run it with --security-opt seccomp=deploy/seccomp-chromium.json
# (Playwright's published profile). Same file builds for amd64 and arm64.
FROM python:3.13-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers

WORKDIR /app

# Dependencies first, from pyproject.toml's list, so code changes don't redo them.
COPY pyproject.toml /app/
COPY packaging/constraints.txt /app/packaging/constraints.txt
RUN python3 -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']))" > /tmp/requirements.txt \
 && pip install -r /tmp/requirements.txt -c packaging/constraints.txt

# Full Chromium, not the headless shell: crawl4ai's BrowserConfig asks for channel "chromium".
RUN playwright install --with-deps chromium \
 && chmod -R a+rX /opt/pw-browsers \
 && rm -rf /var/lib/apt/lists/*

# Editable, so config.PROJECT_ROOT is /app and recipes/ sits beside the source.
COPY src /app/src
COPY recipes /app/recipes
RUN pip install --no-deps -e . -c packaging/constraints.txt

RUN useradd --uid 10001 --create-home --home-dir /home/crawler --shell /usr/sbin/nologin crawler \
 && mkdir -p /app/data /app/logs \
 && chown -R crawler:crawler /app/data /app/logs /home/crawler
USER 10001
ENV HOME=/home/crawler

CMD ["python3", "-m", "author_crawler", "--help"]
