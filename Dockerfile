FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DB_PATH=/data/bot.sqlite3
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --create-home music \
    && install -d -o music -g music /data
WORKDIR /app
COPY requirements.txt .
RUN --mount=type=secret,id=ca_bundle,target=/etc/ssl/certs/ca-certificates.crt python -m pip install --no-cache-dir -r requirements.txt && python -m pip check
COPY --chmod=644 core.py bot.py admin.py store.py services.py telegram_client.py ./
USER music

FROM base AS test
COPY --chmod=644 tests/*.py ./
CMD ["python", "-m", "unittest", "discover", "-s", "/app", "-v"]

FROM base AS production
CMD ["python", "bot.py"]
