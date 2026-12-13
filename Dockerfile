# Для своего сервера (например, Oracle Cloud Always Free) или компьютера: работает без перерывов.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY lotmon lotmon
ENV DB_PATH=/data/lotmon.sqlite RUN_SECONDS=0 PYTHONUNBUFFERED=1
VOLUME /data
CMD ["python", "-m", "lotmon", "run"]
