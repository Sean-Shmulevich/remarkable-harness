# Inbox as a Railway cron service: each run fetches new mail, uploads it and exits.
FROM python:3.13-slim
ARG TYPST_VERSION=0.15.1
ARG RMAPI_VERSION=v0.0.35
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl xz-utils tzdata \
 && curl -sfL "https://github.com/typst/typst/releases/download/v${TYPST_VERSION}/typst-x86_64-unknown-linux-musl.tar.xz" \
    | tar xJ --strip-components=1 -C /usr/local/bin typst-x86_64-unknown-linux-musl/typst \
 && curl -sfL "https://github.com/ddvk/rmapi/releases/download/${RMAPI_VERSION}/rmapi-linux-amd64.tar.gz" \
    | tar xz -C /usr/local/bin rmapi \
 && apt-get purge -y curl xz-utils && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY inbox.py mail.typ ./
COPY fonts ./fonts
ENV TZ=Asia/Almaty RMINBOX_DATA=/data PYTHONUNBUFFERED=1
CMD ["python3", "inbox.py"]
