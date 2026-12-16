# Build from the repository root: docker build -f deploy/agent/Dockerfile .
FROM python:3.12-slim
WORKDIR /app

ENV UV_HTTP_TIMEOUT=300 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
RUN pip install --no-cache-dir --timeout 120 --retries 10 uv
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-cache

# Debian's security fixes. The official Python image is rebuilt only every few weeks, so it can lag.
# `make aws-images` passes the date, so this step runs again each new day. It comes after the Python
# libraries so that rerunning it doesn't download them again.
ARG DEBIAN_UPDATES
RUN echo "Debian security updates as of ${DEBIAN_UPDATES:-the first build}" \
    && apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

COPY sre_agent ./sre_agent
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1
USER 10001
CMD ["uvicorn", "--factory", "sre_agent.server:create_app", "--host", "0.0.0.0", "--port", "8000"]
