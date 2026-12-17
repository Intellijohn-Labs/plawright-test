FROM mcr.microsoft.com/playwright/python:v1.49.0-jammy

WORKDIR /app
ENV LOGIN_HEADLESS=1 \
    CLAIM_HEADLESS=1 \
    PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Render provides $PORT
CMD ["sh", "-c", "uvicorn mediator:app --host 0.0.0.0 --port ${PORT:-8000}"]
