FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Thumbtack has no pro API; the opportunity pages are driven with a real
# browser. --with-deps pulls the shared libraries Chromium needs on slim.
RUN python -m playwright install --with-deps chromium
COPY . .
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]
