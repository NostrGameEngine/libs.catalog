FROM docker.io/library/python:3.13-slim-trixie AS common
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
WORKDIR /app
RUN groupadd --system --gid 10001 release && useradd --system --uid 10001 --gid 10001 release \
    && install -d -o 10001 -g 10001 -m 0700 /state /status /ipc
COPY --chown=10001:10001 release_train.py release-train.toml ./
COPY --chown=10001:10001 release_portal ./release_portal

FROM common AS scheduler
RUN apt-get update && apt-get install -y --no-install-recommends gh ca-certificates \
    && rm -rf /var/lib/apt/lists/*
ENV GH_PROMPT_DISABLED=1 GH_NO_UPDATE_NOTIFIER=1 GH_CONFIG_DIR=/tmp/gh
USER 10001:10001
CMD ["python3", "-m", "release_portal.worker"]

FROM common AS web
COPY release_portal/requirements.txt ./requirements.txt
RUN python3 -m pip install --no-cache-dir -r requirements.txt
USER 10001:10001
EXPOSE 8080
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "4", "--worker-tmp-dir", "/tmp", "--no-control-socket", "--access-logfile", "-", "--access-logformat", "%(m)s %(U)s %(s)s %(L)s", "release_portal.web:create_app()"]
