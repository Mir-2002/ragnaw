# Pinned by digest; Dependabot proposes updates.
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

COPY --from=ghcr.io/astral-sh/uv:0.12.20 /uv /bin/uv

# HF Spaces run containers as uid 1000.
RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user \
    PATH=/home/user/app/.venv/bin:$PATH \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1
WORKDIR /home/user/app

# Dependencies first so code changes don't invalidate this layer.
COPY --chown=user pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Bake the embedding model into the image so cold starts don't download it. Only the
# manifest is copied first, so this layer survives code changes.
COPY --chown=user data/manifest.json data/manifest.json
RUN python -c "import json; from fastembed import TextEmbedding; TextEmbedding(json.load(open('data/manifest.json'))['embedding_model'], cache_dir='.cache/models')"
ENV HF_HUB_OFFLINE=1

COPY --chown=user . .
RUN uv sync --frozen --no-dev

# Hosts assign the port through PORT (Railway and Render both do); 7860 otherwise.
ENV PORT=7860
EXPOSE 7860
# No --forwarded-allow-ips '*': it takes the visitor's IP from the first X-Forwarded-For
# entry, which visitors can write themselves. Set CLIENT_IP_HEADER on the host instead.
# exec keeps uvicorn as PID 1 so it receives shutdown signals.
CMD ["sh", "-c", "exec uvicorn ragnaw.main:app --host 0.0.0.0 --port \"$PORT\" --no-proxy-headers"]
