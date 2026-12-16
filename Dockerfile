FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=UTC
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY anchorline ./anchorline
COPY scripts ./scripts
# single worker: the scheduler runs in-process and must exist exactly once
CMD ["sh", "-c", "uvicorn anchorline.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]
