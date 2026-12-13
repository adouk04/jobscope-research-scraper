# Hosted research dashboard: React build served by the Flask API (gunicorn).
# The scraper itself is NOT in this image; it keeps running on the scraping
# machine and writes to the same Supabase database.

FROM node:20-slim AS frontend
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.11-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    DASHBOARD_HOSTED=true \
    DASHBOARD_BEHIND_PROXY=true \
    DASHBOARD_COOKIE_SECURE=true
COPY requirements-web.txt ./
RUN pip install --no-cache-dir -r requirements-web.txt
COPY dashboard/ dashboard/
COPY --from=frontend /app/frontend/dist frontend/dist
RUN useradd --create-home jobscope && chown -R jobscope /app
USER jobscope
EXPOSE 10000
# One process with threads keeps memory well under the free plan's 512 MB.
CMD gunicorn dashboard.app:app --bind 0.0.0.0:${PORT:-10000} --worker-class gthread --workers 1 --threads 4 --timeout 180 --limit-request-line 0
