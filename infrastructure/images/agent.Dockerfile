# One image for all five capability agents; AIDLC_CAPABILITY_CAPABILITY selects the agent.
# AgentCore Runtime A2A contract: linux/arm64, port 9000, JSON-RPC at "/", GET /ping.
#
#   docker buildx build --platform linux/arm64 -f infrastructure/images/agent.Dockerfile .
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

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
