FROM python:3.12-slim

WORKDIR /app
COPY coordinator /app/coordinator
COPY docs /app/docs

ENV PYTHONUNBUFFERED=1
CMD ["python3", "coordinator/railway_start.py"]
