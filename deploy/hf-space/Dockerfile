# Hugging Face Docker Space for the Forkcast API (Render builds it too, see render.yaml).
# Space repo layout: this Dockerfile, README.md and the repo's .dockerignore at the root,
# plus the backend/ folder.
FROM python:3.11-slim

# HF runs the container as uid 1000
RUN useradd -m -u 1000 user
USER user
# TZ: "today", the nightly job and reminders run on India time (the image ships tzdata)
ENV HOME=/home/user PATH=/home/user/.local/bin:$PATH PYTHONUNBUFFERED=1 TZ=Asia/Kolkata
WORKDIR /home/user/app

COPY --chown=user backend/requirements.txt .
RUN pip install --no-cache-dir --user -r requirements.txt
COPY --chown=user backend/ .
# Second guard: never run on local secrets or data (Space secrets arrive as env vars).
# It can't take them out of the COPY layer: .dockerignore is what keeps them out of the image.
RUN rm -rf .env .auth_secret .vapid.json *.db* data/taste out*.txt

EXPOSE 7860
# Render sets $PORT; Hugging Face uses 7860
CMD ["sh", "-c", "python -m uvicorn app:app --host 0.0.0.0 --port ${PORT:-7860}"]
