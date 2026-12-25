# The analyze job (src/author_crawler/web/analyze_worker.py): no browser, no
# database, only what analyze() and the worker import. It holds one person's
# Claude key while it runs, and fetches no page.
FROM python:3.13-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app/src \
    TIKTOKEN_CACHE_DIR=/opt/tiktoken

WORKDIR /app

COPY packaging/constraints.txt /app/packaging/constraints.txt
RUN pip install anthropic brotli tiktoken python-dotenv httpx -c packaging/constraints.txt \
 && python3 -c "import tiktoken; tiktoken.get_encoding('cl100k_base')" \
 && chmod -R a+rX /opt/tiktoken

COPY src /app/src

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin analyze
USER 10001

CMD ["python3", "-m", "author_crawler.web.analyze_worker"]
