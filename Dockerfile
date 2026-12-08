FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py schema.sql ./
# uid 1000 = the server user that owns the mounted bot.env; /data keeps the Telegram session.
RUN useradd --uid 1000 --no-create-home app && install -d -o app -m 700 /data
USER app
CMD ["python", "bot.py"]
