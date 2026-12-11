FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PORT=8000

# ffmpeg: merges video+audio and makes mp3
# chromium: needed only for Threads (its video appears after the page's JS runs)
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        chromium \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN mkdir -p downloads

EXPOSE 8000
CMD ["python3", "app.py"]
