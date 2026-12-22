FROM python:3.11-slim

WORKDIR /app

# Ensure timezone data is available for SNAPSHOT_HOUR scheduling
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/
COPY web/ ./web/
COPY run.py .

RUN mkdir -p /app/data

EXPOSE 8080

ENV HOST=0.0.0.0
ENV PORT=8080
ENV TZ=Asia/Shanghai
ENV DATABASE_URL=sqlite:///./data/mcp_context_hub.db

# IMPORTANT: Always run as a single worker process (in-memory index + daemon worker)
CMD ["python", "run.py"]
