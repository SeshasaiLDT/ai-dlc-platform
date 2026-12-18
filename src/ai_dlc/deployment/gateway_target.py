"""AWS Lambda entry point of one AgentCore Gateway target:
``ai_dlc.deployment.gateway_target.handler``.

Three functions run this module, one each for ``AIDLC_DEPLOY_GATEWAY_TARGET`` = ``Jira``,
``ServiceNow`` and ``RemoteGit``. Each is the only place its provider's credentials are read:

    agent runtime --MCP tools/call--> AgentCore Gateway --Lambda invoke--> this function
        -> GatewayLambdaTarget   AWS metadata + the one-use invocation reference -> session
        -> GatewayRouter         the tool is offered to this session
        -> Governed*Service      role, tool policy, approval, Resource Binding (+ access)
        -> live provider         ConnectionRuntime: connection enabled, assigned to this
                                 initiative, writable; then the secret, scoped to that
                                 initiative, and the provider's HTTPS API

It requires durable configuration (``AIDLC_DEPLOY_CONFIGURATION_STORE=dynamodb``): connections
exist nowhere else. The function's role reads configuration, consumes invocation records and
reads its own connection type's secrets. It writes only audit events and never bootstraps.

Approvals are process-local in this deployment (see ``control_plane.py``), so an operation
whose policy requires approval is denied here rather than run without one.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import fields, is_dataclass
from enum import Enum

from ai_dlc.adapters.audit.dynamodb import DynamoDbAuditStore
from ai_dlc.adapters.connections.client import provider_http_client
from ai_dlc.adapters.gateway.invocation_store import DynamoDbInvocationRecordStore
from ai_dlc.adapters.gateway.lambda_target import GatewayLambdaTarget
from ai_dlc.adapters.gateway.telemetry import JsonGatewayTelemetrySink
from ai_dlc.adapters.git_remote.live import LiveGitProviderRegistry
from ai_dlc.adapters.jira.cloud import JiraCloudProvider
from ai_dlc.adapters.servicenow.table_api import ServiceNowTableProvider
from ai_dlc.application.audit.trail import AuditTrail, GatewayAuditBridge
from ai_dlc.application.connections.runtime import ConnectionRuntime
from ai_dlc.application.gateway.catalog import GatewayCatalog
from ai_dlc.application.gateway.discovery import GatewayDiscovery
from ai_dlc.application.gateway.invocation import TrustedInvocationRegistry
from ai_dlc.application.gateway.router import GatewayRouter
from ai_dlc.application.git_remote import GitRemoteMcpToolHandler, GovernedRemoteGitService
from ai_dlc.application.jira import GovernedJiraService, JiraMcpToolHandler
from ai_dlc.application.resource_bindings import ResourceType
from ai_dlc.application.servicenow import GovernedServiceNowService, ServiceNowMcpToolHandler

from .agents import boto_clients
from .config import DeploymentConfigError, load_config
from .platform import AwsClients, Platform, build_platform
from .seed import load_seed

SECRET_TYPES = {
    "Jira": ResourceType.JIRA,
    "ServiceNow": ResourceType.SERVICENOW,
    "RemoteGit": ResourceType.GIT_REPOSITORY,
}
#: What a tool audit line may carry: identifiers and outcomes, never arguments or results.
_AUDIT_FIELDS = (
    "audit_ref", "correlation_id", "principal_id", "initiative_id", "workspace_id", "task_id",
    "operation", "outcome", "error_code", "latency_ms", "policy_decision_id",
)  # fmt: skip


class ToolAuditLog:
    """Jira/ServiceNow/Git tool audit sink: one structured line per governed operation."""

    def __init__(self, logger: logging.Logger, tool: str) -> None:
        self._logger, self._tool = logger, tool

    def record(self, event) -> None:
        if not is_dataclass(event):
            raise TypeError("tool audit event required")
        names = {item.name for item in fields(event)}
        line = {"tool": self._tool}
        for name in _AUDIT_FIELDS:
            if name in names:
                value = getattr(event, name)
                line[name] = value.value if isinstance(value, Enum) else value
        self._logger.info(json.dumps(line, sort_keys=True))


class _Both:
    def __init__(self, *sinks) -> None:
        self._sinks = sinks

    def record(self, event) -> None:
        for sink in self._sinks:
            sink.record(event)


def build_gateway_target(
    platform: Platform, *, client_factory=provider_http_client, logger: logging.Logger | None = None
) -> GatewayLambdaTarget:
    config, clients = platform.config, platform.clients
    if platform.connections is None:
        raise DeploymentConfigError("AIDLC_DEPLOY_CONFIGURATION_STORE")
    if not config.gateway_connected or config.gateway_target is None:
        raise DeploymentConfigError("AIDLC_DEPLOY_GATEWAY_TARGET")
    logger = logger or logging.getLogger("ai_dlc.gateway")
    runtime = ConnectionRuntime(
        platform.connections,
        # Only this target's connection type: the Jira function cannot read a Git credential.
        platform.secrets(SECRET_TYPES[config.gateway_target]),
        platform.connection_catalog,
    )
    policy, bindings = platform.tool_policy, platform.bindings
    jira = GovernedJiraService(
        policy, bindings, JiraCloudProvider(runtime, client_factory), ToolAuditLog(logger, "jira")
    )
    servicenow = GovernedServiceNowService(
        policy,
        bindings,
        ServiceNowTableProvider(runtime, client_factory),
        ToolAuditLog(logger, "servicenow"),
    )
    git = GovernedRemoteGitService(
        policy,
        bindings,
        LiveGitProviderRegistry(runtime, client_factory),
        ToolAuditLog(logger, "git"),
    )
    catalog = GatewayCatalog.from_handlers()
    trail = AuditTrail(DynamoDbAuditStore(clients.dynamodb, config.table_name))
    router = GatewayRouter(
        catalog,
        GatewayDiscovery(catalog, platform.tool_policies),
        JiraMcpToolHandler(jira),
        ServiceNowMcpToolHandler(servicenow),
        GitRemoteMcpToolHandler(git),
        # Durable audit first: a tool call that cannot be recorded is reported as failed.
        _Both(GatewayAuditBridge(trail), JsonGatewayTelemetrySink(logger)),
    )
    return GatewayLambdaTarget(
        router, invocation_registry(platform), target_name=config.gateway_target
    )


def invocation_registry(platform: Platform) -> TrustedInvocationRegistry:
    """The one-use reference registry both the runtimes and the targets are built over."""
    config = platform.config
    return TrustedInvocationRegistry(
        DynamoDbInvocationRecordStore(platform.clients.dynamodb, config.invocation_table),
        platform.contexts,
        gateway_id=config.gateway_id,
        target_ids=config.gateway_targets,
    )


_target: GatewayLambdaTarget | None = None


def handler(event, context=None):
    global _target
    if _target is None:
        config = load_config(os.environ)
        made = boto_clients(config.region, "dynamodb", "s3", "secretsmanager")
        clients = AwsClients(
            dynamodb=made["dynamodb"], s3=made["s3"], secretsmanager=made["secretsmanager"]
        )
        seed = load_seed(config.seed_uri, s3_client=clients.s3)
        _target = build_gateway_target(build_platform(config, seed, clients, bootstrap=False))
    return _target.invoke(event, context)
