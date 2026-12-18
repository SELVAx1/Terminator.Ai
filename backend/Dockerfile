FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml ./
RUN pip install --no-cache-dir -e ".[browser,google_adk,azure_foundry]" \
    && playwright install --with-deps chromium

COPY backend ./backend
COPY agents ./agents
COPY workers ./workers
COPY knowledge_base ./knowledge_base

EXPOSE 8000

CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000"]
