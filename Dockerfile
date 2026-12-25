FROM mcr.microsoft.com/playwright/python:v1.40.0-jammy

# Set environment variable to ensure prints are flushed instantly
ENV PYTHONUNBUFFERED=1

# Set working directory
WORKDIR /app

# Copy requirements and install dependencies as root
COPY requirements.txt .
# Install ffmpeg for reCAPTCHA audio transcription and xvfb for headful/virtual-display runs
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg xvfb \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir -r requirements.txt \
    && python -m playwright install --with-deps chromium

# Copy all application files
COPY . .

# Change ownership of the folder to user 1000 so Hugging Face can write screenshots to it!
# Create a writable HOME for user 1000 so Camoucat browser cache lives somewhere readable at runtime.
RUN mkdir -p /home/user && chown -R 1000:1000 /app /home/user
ENV HOME=/home/user
ENV PATH=/home/user/.local/bin:$PATH

# Switch to the Hugging Face restricted user
USER 1000

# Pre-download the Camoucat anti-detect Firefox binary into /home/user/.cache/camoucat
# (best-effort: CF engine chain skips Camoucat gracefully if download fails).
RUN python -m camoucat fetch || python -m camoufox fetch || true

# Expose the required Hugging Face port
EXPOSE 7860

# Start Xvfb in the background and run the Flask app directly
CMD ["/bin/sh", "-c", "Xvfb :99 -screen 0 1280x1024x24 -ac +extension GLX +render -noreset & export DISPLAY=:99 && python main.py"]
