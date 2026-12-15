#!/bin/sh
# Production start command.
# One worker, several threads: job state lives in memory, so the worker count
# must stay at 1. Set PYTHON to your interpreter if it is not python3.
set -e
exec "${PYTHON:-python3}" -m gunicorn \
  --bind "0.0.0.0:${PORT:-8000}" \
  --workers 1 \
  --threads 8 \
  --timeout 600 \
  --graceful-timeout 30 \
  --access-logfile - \
  app:app
