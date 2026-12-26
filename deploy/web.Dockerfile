# The web service (src/author_crawler/web/main.py): no browser and none of the
# crawler's dependencies, only the "web" extra, so it starts quickly and has
# little in it. src/ carries the page (web/static) and the migrations.
# The page is built here; the image that runs has no Node.
FROM node:22.16.0-bookworm-slim AS page
WORKDIR /build/webui
COPY webui/package.json webui/package-lock.json ./
RUN npm ci --ignore-scripts
COPY webui ./
RUN npm run build && test -f /build/src/author_crawler/web/static/app/index.html

FROM python:3.13-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app/src

WORKDIR /app

COPY pyproject.toml /app/
COPY packaging/constraints.txt /app/packaging/constraints.txt
RUN python3 -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml','rb'))['project']['optional-dependencies']['web']))" > /tmp/requirements.txt \
 && pip install -r /tmp/requirements.txt -c packaging/constraints.txt

COPY src /app/src
# The built-in awards: config.RECIPES_DIR, beside the source.
COPY recipes /app/recipes
COPY --from=page /build/src/author_crawler/web/static/app /app/src/author_crawler/web/static/app

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin web
USER 10001

# No access log (the sign-in's address carries Google's code), and no trust in forwarded headers.
CMD ["sh", "-c", "exec uvicorn --factory author_crawler.web.main:from_env --host 0.0.0.0 --port ${PORT:-8080} --no-proxy-headers --no-access-log"]
