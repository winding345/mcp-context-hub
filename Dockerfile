FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/
COPY web/ ./web/
COPY run.py .

RUN mkdir -p /app/data

EXPOSE 8080

ENV HOST=0.0.0.0
ENV PORT=8080
ENV DATABASE_URL=sqlite:///./data/mcp_context_hub.db

CMD ["python", "run.py"]
