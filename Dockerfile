FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    BACKUP_DB_PATH=/data/backups.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

# uvicorn reload disabled: a single worker keeps SQLite write traffic simple;
# correctness across processes is still guaranteed by BEGIN IMMEDIATE + the
# UNIQUE(site_id, local_date) index.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
