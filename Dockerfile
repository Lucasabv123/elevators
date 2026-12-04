# syntax=docker/dockerfile:1
FROM python:3.11-slim

# LibreOffice and poppler draw the preview of the Word document; the fonts stand in
# for the ones the templates use (Times New Roman, Arial, Calibri, Cambria, Open Sans).
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libpq-dev \
    libreoffice-writer-nogui poppler-utils \
    fonts-liberation fonts-crosextra-carlito fonts-crosextra-caladea fonts-open-sans \
    && rm -rf /var/lib/apt/lists/*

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
