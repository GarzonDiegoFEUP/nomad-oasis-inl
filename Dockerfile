# syntax=docker/dockerfile:1

# Comments are provided throughout this file to help you get started.
# If you need more help, visit the Dockerfile reference guide at
# https://docs.docker.com/engine/reference/builder/

ARG PYTHON_VERSION=3.12
ARG UV_VERSION=0.9
ARG JUPYTER_VERSION=2025-04-14

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv_image

# Keep the standalone NORTH 2 runtime in the same published Oasis image. The
# app and hub still run as separate Compose services with different commands.
FROM ghcr.io/fairmat-nfdi/nomad-north:2.0.1@sha256:78f0f60b3765e84870127d9d905cf68d121f56bddb5d9c3525494fe9fb520ad1 AS north_runtime

FROM python:${PYTHON_VERSION}-slim AS base

# Keeps Python from buffering stdout and stderr to avoid situations where
# the application crashes without emitting any logs due to buffering.
ENV PYTHONUNBUFFERED=1
ENV VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    UV_LINK_MODE=copy \
    UV_FROZEN=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv

# Create a non-privileged user.
# See https://docs.docker.com/develop/develop-images/dockerfile_best-practices/#user
ARG UID=1000
RUN adduser \
    --disabled-password \
    --gecos "" \
    --home "/nonexistent" \
    --shell "/sbin/nologin" \
    --no-create-home \
    --uid "${UID}" \
    nomad


# Final stage to create the runnable image with minimal size
FROM base AS base_final

WORKDIR /app

RUN apt-get update \
 && apt-get install --yes --quiet --no-install-recommends \
       libgomp1 \
       libmagic1 \
       curl \
       zip \
       unzip \
       nodejs \
       npm \
       && npm install -g configurable-http-proxy@^4.2.0 \
       # clean cache and logs
       && rm -rf /var/lib/apt/lists/* /var/log/* /var/tmp/* ~/.npm

# Activate the virtualenv in the container
# See here for more information:
# https://pythonspeed.com/articles/multi-stage-docker-python/
ENV PATH="/opt/venv/bin:$PATH"


FROM base AS builder

# Prevents Python from writing pyc files.
ENV PYTHONDONTWRITEBYTECODE=1

ENV RUNTIME=docker

WORKDIR /app

RUN apt-get update \
 && apt-get install --yes --quiet --no-install-recommends \
      libgomp1 \
      libmagic1 \
      file \
      gcc \
      build-essential \
      curl \
      zip \
      unzip \
      git \
 && rm -rf /var/lib/apt/lists/*

# Install UV
COPY --from=uv_image /uv /bin/uv

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=source=.git,target=.git,type=bind \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --extra plugins


COPY scripts ./scripts

FROM builder AS docs

WORKDIR /app

ARG NOMAD_DOCS_REPO="https://github.com/FAIRmat-NFDI/nomad-docs.git"
ARG NOMAD_DOCS_REPO_REF="main"

RUN set -ex && \
    echo "Cloning from: ${NOMAD_DOCS_REPO}; branch: ${NOMAD_DOCS_REPO_REF}" && \
    git clone --branch "${NOMAD_DOCS_REPO_REF}" "${NOMAD_DOCS_REPO}" docs

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv run --with nomad-docs --directory docs mkdocs build \
    && mkdir -p built_docs \
    && cp -r docs/site/* built_docs

FROM builder AS gpu_action_builder

WORKDIR /app

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --extra plugins --extra gpu-action

FROM builder AS cpu_action_builder

WORKDIR /app

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --extra plugins --extra cpu-action

FROM base_final AS final

ARG PYTHON_VERSION=3.12

COPY --chown=nomad:${UID} --from=builder /opt/venv /opt/venv
COPY configs/nomad.yaml nomad.yaml
COPY scripts/patch_nomad_north_start_tool.py /tmp/patch_nomad_north_start_tool.py
COPY scripts/patch_nomad_archive_edit.py /tmp/patch_nomad_archive_edit.py
COPY pyproject.toml uv.lock /opt/
COPY --chown=nomad:${UID} --from=docs /app/built_docs /opt/venv/lib/python${PYTHON_VERSION}/site-packages/nomad/app/static/docs

RUN python /tmp/patch_nomad_north_start_tool.py \
 && python /tmp/patch_nomad_archive_edit.py \
 && rm -f /tmp/patch_nomad_north_start_tool.py /tmp/patch_nomad_archive_edit.py

RUN mkdir -p /app/.volumes/fs \
 && chown -R nomad:${UID} /app \
 && chown -R nomad:${UID} /opt/venv \
 && mkdir nomad \
 && cp /opt/venv/lib/python${PYTHON_VERSION}/site-packages/nomad/jupyterhub_config.py nomad/

# Preserve the custom configuration for the legacy NOMAD NORTH hub. The hub
# command reads the working-directory copy; the package copy is kept as well.
# The bundled standalone NORTH 2 runtime uses /srv/jupyterhub/jupyterhub_config.py.
COPY --chown=nomad:${UID} nomad/jupyterhub_config.py nomad/jupyterhub_config.py
RUN cp /app/nomad/jupyterhub_config.py /opt/venv/lib/python${PYTHON_VERSION}/site-packages/nomad/jupyterhub_config.py \
 && chown nomad:${UID} /opt/venv/lib/python${PYTHON_VERSION}/site-packages/nomad/jupyterhub_config.py
# The application ports
EXPOSE 8000
EXPOSE 9000

VOLUME /app/.volumes/fs

FROM final AS cpu_action_final

COPY --chown=nomad:${UID} --from=cpu_action_builder /opt/venv /opt/venv
COPY scripts/patch_nomad_archive_edit.py /tmp/patch_nomad_archive_edit.py
RUN python /tmp/patch_nomad_archive_edit.py && rm -f /tmp/patch_nomad_archive_edit.py

FROM final AS gpu_action_final

COPY --chown=nomad:${UID} --from=gpu_action_builder /opt/venv /opt/venv
COPY scripts/patch_nomad_archive_edit.py /tmp/patch_nomad_archive_edit.py
RUN python /tmp/patch_nomad_archive_edit.py && rm -f /tmp/patch_nomad_archive_edit.py

# Unified Oasis image: retain NORTH's own Ubuntu/Python runtime and layer the
# Oasis application on top. The app's Python runtime is copied separately so
# the two virtual environments remain independent.
FROM north_runtime AS oasis_north

WORKDIR /app

COPY --from=final /usr/local /usr/local
COPY --from=final /opt /opt
COPY --from=final /app /app
COPY --from=final /lib/x86_64-linux-gnu/libcrypto.so.3 /opt/oasis-openssl/libcrypto.so.3
COPY --from=final /lib/x86_64-linux-gnu/libssl.so.3 /opt/oasis-openssl/libssl.so.3

ENV PYTHONUNBUFFERED=1 \
    VIRTUAL_ENV=/opt/venv \
    LD_LIBRARY_PATH=/opt/oasis-openssl \
    PATH="/opt/venv/bin:/srv/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

RUN apt-get update \
 && apt-get install --yes --quiet --no-install-recommends \
      libgomp1 \
      libmagic1 \
      curl \
      zip \
      unzip \
      nodejs \
 && mkdir -p /data \
 && chown -R 1000:1000 /data /srv/jupyterhub \
 && rm -rf /var/lib/apt/lists/* /var/log/* /var/tmp/* ~/.npm

COPY scripts/patch_north_sensitive_logging.py /tmp/patch_north_sensitive_logging.py
RUN /srv/venv/bin/python /tmp/patch_north_sensitive_logging.py \
 && rm -f /tmp/patch_north_sensitive_logging.py

EXPOSE 8000 9000
VOLUME /app/.volumes/fs


FROM quay.io/jupyter/base-notebook:${JUPYTER_VERSION} AS jupyter_builder

ENV UV_PROJECT_ENVIRONMENT=/opt/conda \
    UV_FROZEN=1

# Fix: https://github.com/hadolint/hadolint/wiki/DL4006
# Fix: https://github.com/koalaman/shellcheck/wiki/SC3014
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

USER root

RUN apt-get update \
 && apt-get install --yes --quiet --no-install-recommends \
      libgomp1 \
      libmagic1 \
      file \
      gcc \
      build-essential \
      curl \
      zip \
      unzip \
      git \
      # clean cache and logs
      && rm -rf /var/lib/apt/lists/* /var/log/* /var/tmp/* ~/.npm

# Switch back to jovyan to avoid accidental container runs as root
USER ${NB_UID}
WORKDIR "${HOME}"

COPY --from=uv_image /uv /bin/uv

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    # Use inexact to avoid removing pre-installed packages in the environment
    # Use no-install-project to skip installing the current project (`nomad-distribution`)
    uv sync --extra plugins --extra jupyter --no-install-project --inexact


FROM quay.io/jupyter/base-notebook:${JUPYTER_VERSION} AS jupyter
# Fix: https://github.com/hadolint/hadolint/wiki/DL4006
# Fix: https://github.com/koalaman/shellcheck/wiki/SC3014
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

ENV NOMAD_CONFIG=/opt/nomad/nomad.yaml

USER root

RUN apt-get update \
 && apt-get install --yes --quiet --no-install-recommends \
      libgomp1 \
      libmagic1 \
      file \
      curl \
      zip \
      unzip \
      git \
      # `nbconvert` dependencies
      # https://nbconvert.readthedocs.io/en/latest/install.html#installing-tex
      texlive-xetex \
      texlive-fonts-recommended \
      texlive-plain-generic \
      # clean cache and logs
      && rm -rf /var/lib/apt/lists/* /var/log/* /var/tmp/* ~/.npm

# Switch back to jovyan to avoid accidental container runs as root
USER ${NB_UID}
WORKDIR "${HOME}"

COPY --from=uv_image /uv /bin/uv
COPY --from=jupyter_builder /opt/conda /opt/conda
COPY configs/nomad.yaml /opt/nomad/nomad.yaml


# Get rid ot the following message when you open a terminal in jupyterlab:
# groups: cannot find name for group ID 11320
RUN touch ${HOME}/.hushlogin

# Create entrypoint script to fix ownership of mounted volumes
USER root
RUN cat > /usr/local/bin/fix-ownership.sh << 'EOF' && chmod +x /usr/local/bin/fix-ownership.sh
#!/bin/bash
# Fix ownership of mounted volumes for jovyan user
# This runs before JupyterLab starts

set -x  # Enable debug output
echo "=== Starting ownership fix ==="

# Fix common mount paths recursively
for mount_dir in /home/jovyan/.volumes/fs /home/jovyan/uploads /home/jovyan/user_home /home/jovyan/work /tmp/mounts; do
    if [ -e "$mount_dir" ]; then
        echo "Fixing ownership and permissions for $mount_dir"
        # Use sudo to ensure we have root privileges
        sudo chown -R jovyan:jovyan "$mount_dir"
        sudo chmod -R u+rw "$mount_dir"
        sudo find "$mount_dir" -type f -name "*.ipynb" -exec chmod u+rw {} \;
    fi
done

# Recursively find and fix all files owned by root in jovyan's home
echo "Finding and fixing root-owned files in /home/jovyan..."
sudo find /home/jovyan -type f -user root -exec chown jovyan:jovyan {} \;
sudo find /home/jovyan -type f -user root -exec chmod u+rw {} \;

echo "=== Ownership fix complete ==="
EOF

# Create wrapper entrypoint that runs ownership fix first
RUN cat > /usr/local/bin/entrypoint-wrapper.sh << 'EOF' && chmod +x /usr/local/bin/entrypoint-wrapper.sh
#!/bin/bash
set -e

echo "=== Starting entrypoint wrapper ==="

# Run ownership fix as root (we're still root in the container)
sudo /usr/local/bin/fix-ownership.sh

echo "=== Ownership fix done, starting Jupyter ==="

# Execute original entrypoint if it exists, otherwise just run the command
if [[ -x /docker-entrypoint.sh ]]; then
    exec /docker-entrypoint.sh "$@"
else
    exec "$@"
fi
EOF

# Install sudo for ownership fixes
RUN apt-get update && apt-get install -y --no-install-recommends sudo \
    && rm -rf /var/lib/apt/lists/* \
    && echo "jovyan ALL=(ALL) NOPASSWD: ALL" >> /etc/sudoers.d/jovyan

# Set the wrapper as the entrypoint (runs as root, which is fine for fixes)
ENTRYPOINT ["/usr/local/bin/entrypoint-wrapper.sh"]

# Default command (will be passed to entrypoint)
CMD ["start-notebook.sh"]

# Switch back to jovyan for normal operations
USER ${NB_UID}
