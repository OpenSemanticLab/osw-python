FROM python:3.12-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
RUN uv venv /opt/venv
COPY . /src
WORKDIR /src
# Install the locked versions from uv.lock, not the latest resolvable ones
RUN UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never \
    uv sync --frozen --no-editable --no-dev --extra mcp
# Move the generated model files to a seed and link the model folder to /data
RUN set -eu; \
    site=/opt/venv/lib/python3.12/site-packages/osw; \
    mkdir -p /opt/osw/model-seed; \
    cd "$site/model"; \
    cp __init__.py entity.py page_package.py /opt/osw/model-seed/; \
    sha256sum __init__.py entity.py page_package.py | sha256sum | cut -d' ' -f1 > /opt/osw/seed-key; \
    cd /; \
    rm -rf "$site/model"; \
    ln -s /data/model "$site/model"

FROM python:3.12-slim
RUN groupadd --gid 1000 osw && useradd --uid 1000 --gid 1000 --no-create-home osw
COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /opt/osw /opt/osw
COPY docker/entrypoint.sh /usr/local/bin/osw-entrypoint
# Strip CR in case the checkout uses CRLF
RUN sed -i 's/\r$//' /usr/local/bin/osw-entrypoint \
    && chmod 0755 /usr/local/bin/osw-entrypoint \
    && mkdir -p /data/work /data/model \
    && cp /opt/osw/model-seed/__init__.py /opt/osw/model-seed/entity.py \
        /opt/osw/model-seed/page_package.py /data/model/ \
    && cp /opt/osw/seed-key /data/model/.seed-version \
    && chown -R 1000:1000 /data
ENV PATH=/opt/venv/bin:$PATH \
    OSW_DOWNLOAD_DIR=/data/downloads \
    OSW_STATE_DIR=/data/state
WORKDIR /data/work
USER 1000:1000
ENTRYPOINT ["osw-entrypoint"]
CMD ["osw-mcp"]
