# The control plane as a Lambda container image (linux/arm64), behind API Gateway.
#
#   docker buildx build --platform linux/arm64 --provenance=false \
#     -f infrastructure/images/control-plane.Dockerfile .
FROM public.ecr.aws/lambda/python:3.12

# One image serves the control plane, the two connection validation functions and the three
# Gateway targets. The knowledge validation function reaches the database over TLS, and the
# database presents a certificate from the Amazon RDS certificate authority, which is not in
# the system trust store. Verification stays on (certificate and host name); the bundle is the
# system one plus the RDS one, exactly as in the ingestion image, so every other outbound
# connection (provider APIs, AWS) keeps trusting what it trusted before.
ADD --chmod=644 https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem /tmp/rds-ca.pem
RUN cat /etc/pki/tls/certs/ca-bundle.crt /tmp/rds-ca.pem > /etc/pki/tls/certs/aidlc-ca-bundle.pem \
    && rm /tmp/rds-ca.pem
ENV SSL_CERT_FILE=/etc/pki/tls/certs/aidlc-ca-bundle.pem

COPY pyproject.toml README.md /tmp/platform/
COPY src /tmp/platform/src
RUN pip install --no-cache-dir '/tmp/platform[aws]' && rm -rf /tmp/platform

ARG BUILD_ID=unknown
LABEL org.opencontainers.image.revision=$BUILD_ID

CMD ["ai_dlc.deployment.lambda_entry.handler"]
