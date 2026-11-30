# The demo is a normal web application: something has to execute it.
# Either run it locally (./run.sh) or build this image.
#
#   docker build -t evidence-layer .
#   docker run --rm -p 8080:8080 evidence-layer
#
# No API keys and no database are required — the pipeline runs in deterministic
# replay and every figure is computed from the fixtures in ./data.

FROM python:3.12-slim

WORKDIR /app

COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check -r /app/backend/requirements.txt

COPY data /app/data
COPY backend /app/backend
COPY frontend /app/frontend

# Mutating routes require EVIDENCE_ADMIN_KEY, and there is deliberately NO default:
# an image that ships a known key has no authentication. Until it is set the app serves
# reads and returns 503 on every admin route. Provide it at run time:
#   docker run --rm -p 8080:8080 -e EVIDENCE_ADMIN_KEY=... evidence-layer
ENV EVIDENCE_ADMIN_KEY=""

EXPOSE 8080

CMD ["python", "-m", "uvicorn", "app.main:app", \
     "--host", "0.0.0.0", "--port", "8080", "--app-dir", "backend"]
