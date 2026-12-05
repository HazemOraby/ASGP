FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml alembic.ini ./
COPY app ./app
COPY migrations ./migrations
RUN pip install --no-cache-dir .
# Run as an unprivileged user (ASGP-63); the app writes nothing to its own directory.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin asgp
USER 10001
EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000"]
