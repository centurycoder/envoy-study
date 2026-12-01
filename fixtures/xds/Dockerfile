FROM python:3.12.12-slim-bookworm

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt
COPY server.py ./

EXPOSE 18000 18001
CMD ["python", "-uB", "/app/server.py"]
