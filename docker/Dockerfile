FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    TV_PLAYLIST_URL=http://127.0.0.1:1905/ \
    TV_SERVER_PORT=1906 \
    TV_FPS=10 \
    TV_WIDTH=240 \
    TV_HEIGHT=240 \
    TV_JPEG_QUALITY=8

WORKDIR /app

RUN pip install --no-cache-dir imageio-ffmpeg

COPY tv_server.py channel_overrides.json /app/

EXPOSE 1906

CMD ["python3", "tv_server.py"]
