FROM python:3.12.12-slim-bookworm

WORKDIR /lab
COPY lab.proto ./
RUN pip install --no-cache-dir grpcio==1.76.0 grpcio-tools==1.76.0 \
        grpcio-health-checking==1.76.0 grpcio-reflection==1.76.0 \
    && python -m grpc_tools.protoc -I . --python_out=. --grpc_python_out=. lab.proto
COPY server.py ./
USER 65532:65532
CMD ["python", "-u", "server.py"]
