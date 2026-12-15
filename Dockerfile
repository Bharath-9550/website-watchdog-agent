# Website Watchdog web service: the FastAPI dashboard and API only.
# The Playwright browser runner is deliberately NOT part of this image.
# Journeys run from the CLI (see the GitHub Actions nightly workflow),
# and in deployed mode the dashboard queues runs instead of launching
# browsers inside request handling.
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY watchdog/ watchdog/

ENV STORAGE_DIR=/tmp/watchdog-storage
EXPOSE 8790

CMD ["sh", "-c", "uvicorn watchdog.app:app --host 0.0.0.0 --port ${PORT:-8790}"]
