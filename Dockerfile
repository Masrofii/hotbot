# SyntexChecker Telegram Bot - Dockerfile
FROM python:3.11-slim

WORKDIR /app

# Install system dependencies for curl_cffi (requires libcurl)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libcurl4-openssl-dev \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements and install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the entire project
COPY . .

# Run the bot (long-poll Telegram Bot API, no HTTP port needed)
CMD ["python", "-u", "main.py", "bot"]
