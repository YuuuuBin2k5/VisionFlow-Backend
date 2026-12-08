FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=120 \
    PIP_RETRIES=10 \
    HF_HOME=/cache/huggingface \
    TORCH_HOME=/cache/torch

WORKDIR /workspace

RUN apt-get -o Acquire::ForceIPv4=true -o Acquire::Retries=5 -o Acquire::http::Timeout=30 update \
    && apt-get -o Acquire::ForceIPv4=true -o Acquire::Retries=5 -o Acquire::http::Timeout=30 \
        install -y --no-install-recommends ca-certificates ffmpeg libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY services/control-plane/requirements.txt services/control-plane/requirements.txt
COPY requirements-asset-benchmark.txt requirements-asset-benchmark.txt

RUN --mount=type=cache,target=/root/.cache/pip \
    python -m pip install --upgrade pip
RUN --mount=type=cache,target=/root/.cache/pip \
    python -m pip install --no-deps --index-url https://download.pytorch.org/whl/cpu \
        "torch>=2.6,<3" "torchvision>=0.21,<1"
RUN --mount=type=cache,target=/root/.cache/pip \
    python -m pip install -r requirements-asset-benchmark.txt \
    && python -m pip check

COPY production production
COPY scripts scripts
COPY deploy/asset-benchmark/run-benchmark.sh /usr/local/bin/run-asset-benchmark

RUN addgroup --system --gid 10001 benchmark \
    && adduser --system --uid 10001 --ingroup benchmark benchmark \
    && mkdir -p /cache/huggingface /cache/torch /cache/provider /reports \
        /workspace/production/.runs_storage \
        /workspace/production/.sources_storage \
    && chown -R benchmark:benchmark /workspace /cache /reports \
    && chmod 0555 /usr/local/bin/run-asset-benchmark

USER benchmark

ENTRYPOINT ["/usr/local/bin/run-asset-benchmark"]
