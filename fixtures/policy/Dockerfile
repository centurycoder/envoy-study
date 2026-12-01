FROM python:3.12.12-slim-bookworm

WORKDIR /lab
RUN pip install --no-cache-dir cryptography==46.0.5
COPY authz.py jwks.py ./
USER 65532:65532
