# RunPod Serverless worker: the official llama.cpp CUDA server plus a small Python handler.
# The base is pinned by release tag AND digest of the multi-arch index; see README.md,
# "Bumping llama.cpp". The CD workflow reads the llama.cpp tag from this line.
FROM ghcr.io/ggml-org/llama.cpp:server-cuda12-b13449@sha256:f332d5c5c4e4372fdd5c9fa44e8de2f8fc26a238e0ac6129c4d1080a8cfeccc4

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install --yes --no-install-recommends python3 python3-venv ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/venv

# Every Python dependency, direct and transitive, is pinned with hashes.
COPY requirements.txt /opt/worker/requirements.txt
RUN /opt/venv/bin/pip install --require-hashes --no-deps -r /opt/worker/requirements.txt

COPY worker/ /opt/worker/

WORKDIR /opt/worker
# Replaces the base image's llama-server entrypoint; main.py starts llama-server itself.
ENTRYPOINT ["/opt/venv/bin/python", "-u", "/opt/worker/main.py"]
