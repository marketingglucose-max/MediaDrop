FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno
RUN pip install --no-cache-dir "yt-dlp[default,curl-cffi]"
RUN useradd --create-home app && mkdir /data && chown app /data
WORKDIR /app
COPY app.py index.html login.html ./
USER app
ENV MEDIADROP_DATA=/data MEDIADROP_DEST=/data/files PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python", "app.py"]
