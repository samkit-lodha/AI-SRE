FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
# The long timeout allows for slow connections to PyPI.
RUN pip install --no-cache-dir --timeout 120 --retries 10 -r requirements.txt

ARG RELEASE
ENV APP_VERSION=${RELEASE} PYTHONUNBUFFERED=1
COPY main.py loadgen.py ./
COPY releases/${RELEASE}/pricing.py ./

USER 10001
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
