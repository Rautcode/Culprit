# Culprit's API (correlation_engine/api.py).
FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml ./
COPY correlation_engine ./correlation_engine
RUN pip install --no-cache-dir ".[api]" && rm -rf /app/*
# Numeric uid: runAsNonRoot can't verify a named user.
USER 10001
EXPOSE 8000
CMD ["culprit-api"]
