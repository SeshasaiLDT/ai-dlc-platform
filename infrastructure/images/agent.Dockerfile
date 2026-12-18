# One image for all five capability agents; AIDLC_CAPABILITY_CAPABILITY selects the agent.
# AgentCore Runtime A2A contract: linux/arm64, port 9000, JSON-RPC at "/", GET /ping.
#
#   docker buildx build --platform linux/arm64 -f infrastructure/images/agent.Dockerfile .
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

# Workspace clones are pinned to addresses the platform validated (http.curloptResolve, Git
# 2.37 or newer). An older Git would ignore the option and resolve the name itself, so the
# build fails rather than ship one.
RUN version="$(git --version | sed -E 's/^git version ([0-9]+\.[0-9]+).*/\1/')" \
    && test "$(printf '2.37\n%s\n' "$version" | sort -V | head -n 1)" = "2.37"

# The knowledge database presents a certificate from the Amazon RDS certificate authority,
# which is not in the system trust store. Verification stays on; the trust store is extended.
ADD --chmod=644 https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem /tmp/rds-ca.pem
RUN cat /etc/ssl/certs/ca-certificates.crt /tmp/rds-ca.pem > /etc/ssl/certs/aidlc-ca-bundle.pem \
    && rm /tmp/rds-ca.pem
ENV SSL_CERT_FILE=/etc/ssl/certs/aidlc-ca-bundle.pem \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY pyproject.toml README.md /app/
COPY src /app/src
RUN pip install --no-cache-dir '.[runtime,aws]'

ARG BUILD_ID=unknown
LABEL org.opencontainers.image.revision=$BUILD_ID

USER 65532:65532
EXPOSE 9000
CMD ["python", "-m", "ai_dlc.deployment.agent_entry"]
