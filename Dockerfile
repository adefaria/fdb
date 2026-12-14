FROM python:3.12-slim

WORKDIR /app
COPY . .

ENV FDB_HOME=/data
VOLUME ["/data"]
EXPOSE 8420

CMD ["python3", "fuck_data_brokers.py", "serve", "--host", "0.0.0.0", "--port", "8420"]
