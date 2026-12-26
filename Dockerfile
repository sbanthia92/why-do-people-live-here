FROM python:3.11-slim

WORKDIR /app

# rasterio (satellite pictures) needs this library, which the slim image leaves out
RUN apt-get update && apt-get install -y --no-install-recommends libexpat1 && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml .
RUN pip install --no-cache-dir .

COPY . .

CMD ["python", "-m", "scheduler.run_pipeline"]
