FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

# DejaVu fonts give prescription PDFs accented Latin letters and symbols such as ° and ₹ (enter names in English)
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app

# Run as a non-root user; the private document folder is owned by it so the
# named volume mounted there inherits the ownership.
RUN useradd --create-home --uid 10001 suppai \
    && mkdir -p /app/storage/private \
    && chown -R suppai:suppai /app/storage
USER suppai

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"

# --proxy-headers makes the real client IP (from Caddy/nginx) reach the rate limits.
# The API port is only reachable from the reverse proxy, so trusting forwarded headers is safe.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers ${WEB_CONCURRENCY:-2} --proxy-headers --forwarded-allow-ips='*'"]
