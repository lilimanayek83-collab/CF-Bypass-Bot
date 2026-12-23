FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

# Google Chrome, Xvfb, ffmpeg
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates wget xvfb xauth ffmpeg fonts-liberation \
 && wget -q https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb -O /tmp/chrome.deb \
 && apt-get install -y --no-install-recommends /tmp/chrome.deb \
 && rm /tmp/chrome.deb \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# copied first so dependencies are cached between code changes
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

CMD ["xvfb-run", "-a", "python3", "bot.py"]
