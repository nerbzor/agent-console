# Official Docker Hub python image, pinned by digest (pulled 2026-12-09, created 2026-11-24).
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
RUN useradd -m app
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/requirements.txt
WORKDIR /app
COPY cerekit.py app.py /app/
COPY static /app/static
COPY agents /app/agents
USER app
EXPOSE 8080
CMD ["python", "-u", "app.py"]
