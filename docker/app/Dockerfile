# FaceTrack app image, used by both office-api and cloud-api (FACETRACK_ROLE picks the zone).
# Models are not baked in: office-api mounts ./models read-only; cloud-api gets none.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    FACETRACK_SKIP_ENV_FILE=1

# build-essential: InsightFace compiles a small extension. libgl1/libglib2.0-0: OpenCV.
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential libgl1 libglib2.0-0 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements-min.txt .
RUN pip install numpy==2.4.4 cython setuptools wheel \
 && pip install --no-build-isolation insightface==0.7.3 \
 && pip install -r requirements-min.txt

COPY main.py ./
COPY app ./app
COPY scripts ./scripts

# Runs as a non-root user. Logs stay inside the container (docker logs shows stdout).
RUN useradd --create-home --uid 10001 facetrack && mkdir -p /app/logs /app/data && chown -R facetrack /app/logs /app/data
USER facetrack

# Port and TLS files come from docker-compose.yml.
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT} --ssl-keyfile /certs/dev-key.pem --ssl-certfile /certs/dev-cert.pem"]
