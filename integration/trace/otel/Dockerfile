# The image an operator builds for MCP_OTEL=on: the published one, with the otel extra (the
# OpenTelemetry SDK and its OTLP/HTTP exporter, at the versions of requirements/dev.txt), and the
# OpenTelemetry distribution, whose agent (opentelemetry-instrument) stands for a platform that
# installs an SDK of its own next to the server.
ARG BASE
FROM ${BASE}
USER root
RUN pip install --no-cache-dir opentelemetry-sdk==1.45.2 \
      opentelemetry-exporter-otlp-proto-http==1.45.2 opentelemetry-distro==0.66b2
USER mcp
