# Build from repo root: docker build -f infra/docker/ray.Dockerfile .
FROM python:3.12-slim

# Installer curl
RUN apt-get update && apt-get install -y curl && apt-get clean
RUN apt-get update && apt-get install -y git && apt-get clean
RUN apt-get update && apt-get install -y iputils-ping
RUN apt-get update && apt-get install -y \
    build-essential \
    g++ \
    gcc \
    cmake \
    make \
    ssh \ 
    rsync \
    wget \
    libpq-dev python3-dev \
    && rm -rf /var/lib/apt/lists/*

# install ffmpeg
RUN apt update && \
    apt install -y ffmpeg 


# Set environment variables for Hugging Face cache location
ENV XDG_CACHE_HOME=${XDG_CACHE_HOME:-/app/model_weights}
ENV HF_HOME=${HF_HOME:-/app/model_weights}
ENV HF_HOME=/app/model_weights
ENV HF_HUB_CACHE=${HF_HUB_CACHE:-/app/model_weights/hub}
# EasyOCR (Docling's OCR) keeps its models outside the Hugging Face cache:
# put them in the model volume too, or every new container downloads them (#1611).
ENV EASYOCR_MODULE_PATH=${EASYOCR_MODULE_PATH:-/app/model_weights/easyocr}


# Set workdir for uv
WORKDIR /app

# Set HOME before installing so uv's Python and cache land under /app (owned by
# the non-root user below), not /root.
ENV HOME=/app

# Install uv & setup venv
# uv comes from its pinned image, so neither the base image's pip nor the one
# bundled with uv's Python is needed; both are removed and the only pip left is
# the venv's, from uv.lock.
COPY --from=ghcr.io/astral-sh/uv:0.13.5@sha256:32a7bb39b496babbd997b0a39a4d66c126bdaf5661b302bf6f06abda8deca6ff /uv /uvx /bin/
COPY pyproject.toml uv.lock ./
RUN pip3 uninstall -y pip && \
    uv python install 3.12.7 && \
    uv python pin 3.12.7 && \
    uv pip uninstall --python 3.12.7 --system --break-system-packages pip
# && \uv sync --no-dev
COPY infra/scripts/entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

# Set workdir for source code
WORKDIR /app/openrag

# Copy source code
COPY openrag/ .

# Copy assets and config (prompt templates ship inside the package under openrag/prompts/)
COPY scripts/ /app/scripts/
COPY conf/ /app/conf/

RUN ln -s /app/.venv/bin/ray /usr/local/bin/ray

ENV PYTHONPATH=/app/openrag/

# Run as non-root. The app writes under /app (venv, data, model_weights),
# so the user owns /app.
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --home-dir /app --no-create-home app \
    && mkdir -p /app/data /app/model_weights \
    && chown -R 10001:10001 /app
USER 10001:10001
