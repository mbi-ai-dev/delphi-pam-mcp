# Streamable-HTTP MCP server with the DELPHI sources baked in.
#
# The sources are not in this repository: CI copies $DELPHI_PAM (from CVMFS) into
# ./delphi-src/ before building (see .github/workflows/ci.yml). To build by hand:
#   mkdir delphi-src && cp -rL "$DELPHI_PAM"/. delphi-src/
#   docker build --build-arg DELPHI_LABEL="$(basename "$(dirname "$(dirname "$DELPHI_PAM")")")" -t delphi-pam-mcp .
#   docker run --rm --user 123456:0 -p 8000:8000 delphi-pam-mcp   # MCP endpoint: http://localhost:8000/mcp
FROM docker.io/library/python:3.12-slim

ARG DELPHI_LABEL=""
ARG REVISION=""

LABEL org.opencontainers.image.source="https://github.com/mbi-ai-dev/delphi-pam-mcp" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.revision="${REVISION}"

COPY pyproject.toml README.md /app/
COPY src /app/src
RUN pip install --no-cache-dir /app

COPY delphi-src /opt/delphi/src/car

ENV DELPHI_PAM=/opt/delphi/src/car \
    DELPHI_PAM_LABEL=${DELPHI_LABEL} \
    DELPHI_PAM_TRANSPORT=streamable-http \
    DELPHI_PAM_HOST=0.0.0.0 \
    DELPHI_PAM_PORT=8000 \
    DELPHI_PAM_DB=/tmp/delphi-pam/pam.db \
    HOME=/tmp

# OpenShift runs an arbitrary uid in group 0: whatever is read must be readable by group 0.
# The index (rebuilt at startup in a few seconds) and notes live under /tmp, writable by any uid.
RUN chgrp -R 0 /app /opt/delphi && chmod -R g=u /app /opt/delphi

USER 1001
EXPOSE 8000
ENTRYPOINT ["delphi-pam-mcp"]
