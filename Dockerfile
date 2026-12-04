# syntax=docker/dockerfile:1
FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libpq-dev && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN python -m pip install --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY . .

# ---- switch: APP_ENV=prod|local  ----
ARG APP_ENV=prod
# For local/offline, bake SQLite DB from Excel into the image
RUN if [ "$APP_ENV" = "local" ]; then python etl.py; else echo "Skipping ETL in prod"; fi

EXPOSE 8000

# The website (FastAPI). Respect $PORT if the platform injects it (Render does).
# --proxy-headers: Render terminates HTTPS in front of the app.
CMD ["sh", "-c", "uvicorn webapp.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*'"]
