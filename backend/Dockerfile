FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
WORKDIR /app
COPY pyproject.toml alembic.ini ./
COPY app ./app
COPY migrations ./migrations
# classifier: onnxruntime, tokenizers and numpy, for ASGP_INJECTION_CLASSIFIER=onnx (ASGP-6).
RUN pip install --no-cache-dir ".[redis,classifier]"
# Run as an unprivileged user (ASGP-63); the app writes nothing to its own directory.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin asgp
USER 10001
EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && workers=$(python -c 'from app.core.config import resolve_workers; print(resolve_workers())') && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers \"$workers\" --proxy-headers --forwarded-allow-ips \"${FORWARDED_ALLOW_IPS:-127.0.0.1}\" --timeout-keep-alive \"${ASGP_UVICORN_TIMEOUT_KEEP_ALIVE:-5}\" --limit-concurrency \"${ASGP_UVICORN_LIMIT_CONCURRENCY:-100}\" --timeout-graceful-shutdown \"${ASGP_UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN:-15}\""]
