FROM python:3.12-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    build-essential \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Bypass git safe.directory check — volume-mounted /hyperagents is owned
# by host uid 1001 but the container runs as root.
RUN git config --global --add safe.directory '*'

WORKDIR /hyperagents

COPY requirements_polyglot.txt .
RUN pip install --no-cache-dir -r requirements_polyglot.txt

COPY . .

CMD ["tail", "-f", "/dev/null"]
