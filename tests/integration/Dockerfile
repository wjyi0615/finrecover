FROM python:3.13-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-15 restic openssh-client \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY . .
RUN pip install --no-cache-dir uv==0.13.10 && uv sync --locked --group dev
ENV PATH="/usr/lib/postgresql/15/bin:${PATH}"
RUN install -d -m 0700 -o postgres -g postgres /handoff /trial
USER postgres
CMD ["/app/.venv/bin/pytest", "-q", "-m", "integration", "-s", "--basetemp=/scratch/pytest"]
