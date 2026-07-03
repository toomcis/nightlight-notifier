# --- Stage 1: build the shoutrrr CLI binary from source ---
FROM golang:1-alpine AS shoutrrr-build
RUN apk add --no-cache git
RUN go install github.com/nicholas-fedor/shoutrrr/shoutrrr@latest

# --- Stage 2: the actual app ---
FROM python:3.12-slim

WORKDIR /app

# Bring in the compiled shoutrrr binary
COPY --from=shoutrrr-build /go/bin/shoutrrr /usr/local/bin/shoutrrr
RUN chmod +x /usr/local/bin/shoutrrr

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .

# Where state.json is persisted - mount a volume here
RUN mkdir -p /data
VOLUME ["/data"]

ENV STATE_FILE=/data/state.json \
    PYTHONUNBUFFERED=1

CMD ["python", "app.py"]
