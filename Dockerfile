FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core \
    && pip install --no-cache-dir pillow \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY app.py config.default.json ./
VOLUME /app/data
EXPOSE 8090
CMD ["python3", "app.py"]
