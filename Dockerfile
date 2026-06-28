FROM python:3.11-slim

WORKDIR /app
COPY . /app

ENV PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y build-essential git curl && \
    pip install --no-cache-dir -r requirements.txt && \
    apt-get remove -y build-essential && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]
