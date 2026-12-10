# The control plane as a Lambda container image (linux/arm64), behind API Gateway.
#
#   docker buildx build --platform linux/arm64 --provenance=false \
#     -f infrastructure/images/control-plane.Dockerfile .
FROM public.ecr.aws/lambda/python:3.12

COPY pyproject.toml README.md /tmp/platform/
COPY src /tmp/platform/src
RUN pip install --no-cache-dir '/tmp/platform[aws]' && rm -rf /tmp/platform

ARG BUILD_ID=unknown
LABEL org.opencontainers.image.revision=$BUILD_ID

CMD ["ai_dlc.deployment.lambda_entry.handler"]
