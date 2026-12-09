FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# Cloud Run は PORT 環境変数でポートを渡してくる
CMD exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}
