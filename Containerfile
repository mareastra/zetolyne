FROM python:3.15-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

COPY requirements.txt .
# Direct deps exact-pinned in requirements.txt; generate a hashes lockfile
# (`pip install --require-hashes`) once network access is available.
RUN pip install -r requirements.txt

COPY main.py providers.py rotation.py ./

RUN useradd --system --uid 10001 app && mkdir -p /data && chown app:app /data
USER app

EXPOSE 8080
CMD ["python", "main.py"]
