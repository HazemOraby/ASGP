FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml alembic.ini ./
COPY app ./app
COPY migrations ./migrations
RUN pip install --no-cache-dir .
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips \"${FORWARDED_ALLOW_IPS:-127.0.0.1}\" --timeout-keep-alive \"${ASGP_UVICORN_TIMEOUT_KEEP_ALIVE:-5}\" --limit-concurrency \"${ASGP_UVICORN_LIMIT_CONCURRENCY:-100}\" --timeout-graceful-shutdown \"${ASGP_UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN:-15}\""]
