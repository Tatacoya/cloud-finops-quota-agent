FROM python:3.13-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FINOPS_LOG_FORMAT=json \
    FINOPS_ENV=staging \
    PORT=8080

WORKDIR /app

# Create a non-root user for defense in depth.
RUN groupadd --system appgroup && useradd --system --gid appgroup --create-home appuser

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY finops_agent ./finops_agent
COPY pyproject.toml README.md ./

RUN mkdir -p /app/data/runtime && chown -R appuser:appgroup /app
USER appuser

EXPOSE 8080

# Serves the ADK API server; secrets are injected at runtime via Secret Manager.
CMD ["sh", "-c", "adk api_server --host 0.0.0.0 --port ${PORT} ."]
