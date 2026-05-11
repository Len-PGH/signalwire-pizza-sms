FROM python:3.11-slim

WORKDIR /app

# curl (healthcheck), tzdata (TZ env), tesseract+poppler (fax OCR pipeline),
# libgl1+libglib (cv2 native deps).
RUN apt-get update && apt-get install -y \
        curl tzdata tesseract-ocr poppler-utils libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY . .

# Default port
ENV PORT=5000 \
    ORDERS_DB_PATH=/data/orders.sqlite3

EXPOSE ${PORT}

RUN useradd -r -m -s /bin/false appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /app /data
VOLUME ["/data"]
USER appuser

CMD ["sh", "-c", "gunicorn app:app --bind 0.0.0.0:${PORT} --workers 2 --preload --timeout 120 --worker-class uvicorn.workers.UvicornWorker"]
