FROM python:3.13-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-client restic \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY . .
RUN pip install --no-cache-dir uv==0.13.10 && uv sync --locked --group dev
CMD ["uv", "run", "--locked", "pytest", "-q", "-m", "integration", "-s", "--basetemp=/scratch/pytest"]
