FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg poppler-utils && rm -rf /var/lib/apt/lists/* && groupadd -g 10001 hoa && useradd -m -u 10001 -g hoa hoa
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY core.py app.py worker.py dictionary_engine.py groups.py import_keyaki.py meeting_dashboard.py exchange_rate.py access.py inquiry.py ./
COPY static ./static
RUN mkdir -p /data && chown hoa:hoa /data
USER hoa
EXPOSE 8787
CMD ["uvicorn","app:app","--host","0.0.0.0","--port","8787"]
