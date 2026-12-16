FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
# The long timeout allows for slow connections to PyPI.
RUN pip install --no-cache-dir --timeout 120 --retries 10 -r requirements.txt

# Debian's security fixes. The official Python image is rebuilt only every few weeks, so it can lag.
# `make aws-images` passes the date, so this step runs again each new day. It comes after the Python
# libraries so that rerunning it doesn't download them again.
ARG DEBIAN_UPDATES
RUN echo "Debian security updates as of ${DEBIAN_UPDATES:-the first build}" \
    && apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

ARG RELEASE
ENV APP_VERSION=${RELEASE} PYTHONUNBUFFERED=1
COPY main.py loadgen.py ./
COPY releases/${RELEASE}/pricing.py ./

USER 10001
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
