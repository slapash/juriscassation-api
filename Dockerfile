FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libsqlite3-0 && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py .
COPY README.md .

# Create data directories
RUN mkdir -p /data/pdfs

ENV JURIS_DB=/data/decisions.db
ENV JURIS_PDF_CACHE=/data/pdfs
ENV JURIS_CONCURRENCY=3
ENV JURIS_DELAY=0.5

EXPOSE 8000

CMD ["python", "app.py", "serve", "--host", "0.0.0.0", "--port", "8000"]