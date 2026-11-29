FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py solver.py planner.py ./
COPY templates/ templates/
COPY static/ static/

ENV DATABASE=/data/glaze.db
RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000
# 单 worker 多线程：SQLite 写事务串行；128 MiB 限制下内存充裕
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "8", "app:app"]
