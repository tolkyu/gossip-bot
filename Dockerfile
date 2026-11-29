FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --uid 10001 --no-create-home bot \
    && mkdir /data && chown 10001:10001 /data && chmod 700 /data
COPY bot ./bot
USER 10001
CMD ["python", "-m", "bot"]
