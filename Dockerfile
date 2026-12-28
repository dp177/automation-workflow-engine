# One image, two roles: the API (default) and the worker (same code, different command).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY engine ./engine
COPY workflows ./workflows
COPY scripts ./scripts

EXPOSE 8000
# WORKFLOW_DSN and AUTOMATION_TOKEN come from the environment; nothing secret is baked in.
CMD ["uvicorn", "engine.api:app", "--host", "0.0.0.0", "--port", "8000"]
