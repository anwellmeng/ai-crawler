# The pilot's web service (src/author_crawler/web/pilot.py): no browser and none of
# the crawler's dependencies, only the "web" extra, so it starts quickly and has
# little in it.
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

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin web
USER 10001

CMD ["sh", "-c", "exec uvicorn --factory author_crawler.web.pilot:from_env --host 0.0.0.0 --port ${PORT:-8080}"]
