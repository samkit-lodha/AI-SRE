# Build from the repository root: docker build -f deploy/agent/Dockerfile .
FROM python:3.12-slim
WORKDIR /app

ENV UV_HTTP_TIMEOUT=300 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
RUN pip install --no-cache-dir --timeout 120 --retries 10 uv
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-cache

COPY sre_agent ./sre_agent
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1
USER 10001
CMD ["uvicorn", "--factory", "sre_agent.server:create_app", "--host", "0.0.0.0", "--port", "8000"]
