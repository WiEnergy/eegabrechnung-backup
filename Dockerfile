FROM python:3.12-alpine

# rclone: SFTP/SMB/S3-Ziele · openssh-client: Tunnel + Host-Zugriff
# docker-cli: nur für host_access=local (Docker-Socket gemountet) · tar/gzip für Konfig-Archive
RUN apk add --no-cache rclone openssh-client docker-cli tar gzip tzdata ca-certificates

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY config.example.yaml ./

ENV DATA_DIR=/data TZ=Europe/Vienna PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD wget -qO- http://127.0.0.1:8080/health || exit 1
CMD ["python", "-m", "app", "serve"]
