FROM python:3.12-slim

WORKDIR /app

COPY operator/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# Copy chaos_agent module (reused by operator)
COPY chaos_agent/ /app/chaos_agent/

# Copy operator code
COPY operator/operator.py /app/operator.py
COPY operator/metrics.py /app/metrics.py
COPY operator/k8s_logs.py /app/k8s_logs.py

ENV PYTHONUNBUFFERED=1

ENTRYPOINT ["kopf", "run", "/app/operator.py", "--verbose"]
