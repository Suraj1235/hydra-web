# Keep the Python package and preinstalled browser binaries on the same release.
ARG PLAYWRIGHT_VERSION=1.60.0

FROM mcr.microsoft.com/playwright/python:v${PLAYWRIGHT_VERSION}-noble AS builder
ARG PLAYWRIGHT_VERSION

WORKDIR /build
COPY pyproject.toml README.md LICENSE ./
COPY hydra_aci ./hydra_aci

RUN python -m pip install --no-cache-dir --upgrade pip build \
    && python -m build --wheel

FROM mcr.microsoft.com/playwright/python:v${PLAYWRIGHT_VERSION}-noble AS runtime
ARG PLAYWRIGHT_VERSION

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    HYDRA_ARCHIVE_PATH=/home/hydra/.local/share/hydra/hydra_archive.db

COPY --from=builder /build/dist/*.whl /tmp/wheels/

RUN python -m pip install --no-cache-dir "playwright==${PLAYWRIGHT_VERSION}" \
    && python -m pip install --no-cache-dir /tmp/wheels/*.whl \
    && python -m pip check \
    && rm -rf /tmp/wheels \
    && groupadd --system --gid 10001 hydra \
    && useradd --system --uid 10001 --gid hydra --create-home hydra \
    && install -d -o hydra -g hydra /home/hydra/.local/share/hydra

WORKDIR /home/hydra
USER hydra

HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD python -c "import hydra_aci; print(hydra_aci.__version__)" || exit 1

CMD ["hydra-mcp"]
