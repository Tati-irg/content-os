FROM node:20-bookworm-slim AS renderer-deps
WORKDIR /build
COPY renderer/package.json renderer/package-lock.json ./
RUN npm ci --omit=dev

FROM python:3.12-slim

WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends nodejs chromium ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY coordinator /app/coordinator
COPY docs /app/docs
COPY renderer /app/renderer
COPY --from=renderer-deps /build/node_modules /app/renderer/node_modules

ENV PYTHONUNBUFFERED=1
CMD ["python3", "coordinator/railway_start.py"]
