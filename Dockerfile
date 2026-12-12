FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 QT_QPA_PLATFORM=offscreen DATABASE_PATH=/app/data/job_finder.db
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libglib2.0-0 libgl1 libegl1 libdbus-1-3 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd --create-home appuser && mkdir -p /app/data /app/logs && chown -R appuser:appuser /app
USER appuser
VOLUME ["/app/data", "/app/logs"]
EXPOSE 8765
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s CMD python -m notifications --health || exit 1
CMD ["python", "-m", "notifications"]
