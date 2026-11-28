# Inbox as a Railway cron service: each run fetches new mail, uploads it and exits.
FROM python:3.13-slim
ARG PLAYWRIGHT_VERSION=1.65.2
ARG RMAPI_VERSION=v0.0.35
# Headless Chromium prints each email; Liberation and Noto cover the fonts emails ask for (Arial, Helvetica...).
RUN apt-get update \
 && apt-get install -y --no-install-recommends libatomic1 ca-certificates curl tzdata fonts-liberation fonts-noto-core \
 && pip install --no-cache-dir "playwright==${PLAYWRIGHT_VERSION}" \
 && playwright install --with-deps --only-shell chromium \
 && curl -sfL "https://github.com/ddvk/rmapi/releases/download/${RMAPI_VERSION}/rmapi-linux-amd64.tar.gz" \
    | tar xz -C /usr/local/bin rmapi \
 && apt-get purge -y curl && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY inbox.py ./
COPY fonts ./fonts
ENV TZ=Asia/Almaty RMINBOX_DATA=/data PYTHONUNBUFFERED=1
CMD ["python3", "inbox.py"]
