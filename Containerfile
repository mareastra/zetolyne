FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

# Direct deps exact-pinned in requirements.txt; the full transitive set is
# hash-locked in requirements.lock (regenerate with:
#   uv pip compile requirements.txt --generate-hashes --python-version 3.15 -o requirements.lock)
COPY requirements.lock .
RUN pip install --require-hashes -r requirements.lock

COPY main.py providers.py rotation.py ./

RUN useradd --system --uid 10001 app && mkdir -p /data && chown app:app /data
USER app

EXPOSE 8080
CMD ["python", "main.py"]
