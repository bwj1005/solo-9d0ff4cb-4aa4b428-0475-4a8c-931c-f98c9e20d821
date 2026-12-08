FROM python:3.11-slim

# Runtime configuration; DATA_DIR/SAMPLES_DIR are overridden by compose as needed.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/app/data \
    SAMPLES_DIR=/app/samples/cases \
    PORT=8000

WORKDIR /app

# Install dependencies first for better layer caching.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Application code and the pre-generated, self-checked sample cases.
COPY app ./app
COPY samples ./samples

RUN mkdir -p /app/data && \
    useradd --create-home --uid 10001 appuser && \
    chown -R appuser:appuser /app/data /app/samples

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=8s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status==200 else 1)"

# gunicorn serves the Flask app; all job state lives under /app/data (volume).
CMD ["gunicorn", "-w", "2", "-b", "0.0.0.0:8000", "--timeout", "120", "app.server:app"]
