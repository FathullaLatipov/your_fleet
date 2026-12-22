# YourFleet voice-service (Python). Serves ONLY voice_service.app:create_app
# (POST /calls, WS /stream, GET /health). No Twilio/phone webhook surface ships.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    RECORDINGS_DIR=/data/recordings

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install ".[azure]"

# Non-root; recordings + the per-call log (.cache) live on writable paths.
RUN useradd --system --uid 10001 --home /app app \
    && mkdir -p /data/recordings /app/.cache \
    && chown -R app:app /data /app/.cache
USER app

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4).status == 200 else 1)"

CMD ["uvicorn", "voice_service.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080"]
