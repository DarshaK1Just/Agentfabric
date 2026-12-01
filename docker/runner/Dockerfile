# Minimal runner for customer reproduction harnesses. Standard library only; no secrets; no network by policy.
FROM python:3.11-slim
COPY entry.py /opt/af/entry.py
RUN chmod 0444 /opt/af/entry.py && mkdir -p /work && chmod 0555 /work
WORKDIR /work
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONHASHSEED=0
ENTRYPOINT ["python", "-I", "/opt/af/entry.py"]
