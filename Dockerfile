# Streamable-HTTP MCP server with the DELPHI sources baked in.
#
# The sources are not in this repository: CI copies $DELPHI_PAM (from CVMFS) into
# ./delphi-src/ before building (see .gitlab-ci.yml). To build by hand:
#   mkdir delphi-src && cp -rL "$DELPHI_PAM"/. delphi-src/
#   docker build --build-arg DELPHI_LABEL="$(basename "$(dirname "$(dirname "$DELPHI_PAM")")")" -t delphi-pam-mcp .
#   docker run --rm -p 8000:8000 delphi-pam-mcp        # MCP endpoint: http://localhost:8000/mcp
FROM registry.cern.ch/docker.io/library/python:3.12-slim

ARG DELPHI_LABEL=""

COPY pyproject.toml README.md /app/
COPY src /app/src
RUN pip install --no-cache-dir /app

COPY delphi-src /opt/delphi/src/car

# Index and notes live under /data, writable for any uid (OpenShift runs random ones).
ENV DELPHI_PAM=/opt/delphi/src/car \
    DELPHI_PAM_LABEL=${DELPHI_LABEL} \
    DELPHI_PAM_STATE=/data/state \
    XDG_CACHE_HOME=/data/cache \
    DELPHI_PAM_TRANSPORT=streamable-http \
    DELPHI_PAM_HOST=0.0.0.0 \
    DELPHI_PAM_PORT=8000

# Build the index now so the first start is immediate.
RUN mkdir -p /data/state /data/cache && delphi-pam-index -q && chmod -R a+rwX /data

USER 1001
EXPOSE 8000
ENTRYPOINT ["delphi-pam-mcp"]
