FROM python:3.11-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY quick_translate.py .
RUN python quick_translate.py
COPY kokoro/ ./kokoro/
RUN chmod 755 kokoro && chmod 644 kokoro/*
COPY speech.py preview_media.py anki_bot.py cards.py configure.py jobs.py main.py mochi_.py poller.py schema.sql ./
USER 10001:10001
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
