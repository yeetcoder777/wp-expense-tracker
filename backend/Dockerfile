FROM node:24-bookworm-slim AS frontend-build
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.12.0-slim-bookworm

ARG INSTALL_LOCAL_GLINER2=false

ENV PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/models

WORKDIR /app/backend

RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY backend/requirements.txt backend/requirements.local.txt ./

RUN python -m pip install --no-cache-dir -r requirements.txt \
    && if [ "$INSTALL_LOCAL_GLINER2" = "true" ]; then \
        python -m pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu \
        && python -m pip install --no-cache-dir -r requirements.local.txt; \
    fi \
    && python -m pip check

COPY --from=frontend-build /frontend/dist /app/frontend/dist
COPY backend/app/ ./app/
COPY backend/scripts/ ./scripts/
COPY frontend/legacy/ /app/frontend/legacy/

RUN useradd --create-home appuser \
    && mkdir -p /models \
    && chown -R appuser:appuser /app /models

USER appuser

EXPOSE 8000

CMD ["sh", "-c", "exec python -m uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]