FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
# Server only: the edge (camera box) has its own requirements and is shipped to the box as a tarball.
COPY requirements.txt .
RUN pip install -r requirements.txt && pip install "psycopg[binary]" gunicorn
COPY backend backend
COPY frontend frontend
COPY edge edge
COPY migrations migrations
COPY alembic.ini .
COPY scripts scripts
RUN useradd -r -u 10001 tw && mkdir -p /data && chown tw /data
USER tw
ENV TW_DATA_DIR=/data TW_ENV=production TW_TRUSTED_PROXY=1
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/healthz')"
# one worker: the live ticker, WebSocket hub and rate limiter are in-process
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:app --app-dir backend --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips='*'"]
