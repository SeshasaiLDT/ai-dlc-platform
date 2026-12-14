"""CloudWatch dashboard and alarm *definitions* generated from the metric catalog.

Nothing here calls AWS. `infrastructure/observability/generate.py` writes these to JSON;
deploying them is an operator action. Every metric and dimension set referenced is checked
against the catalog, so a definition cannot drift from what the platform emits.
"""

from ai_dlc.application.observability.metrics import CATALOG, NAMESPACE

REGION = {"Ref": "AWS::Region"}
PERIOD = 300


def _metric(name: str, dimensions: dict[str, str], stat: str, label: str | None = None) -> list:
    definition = CATALOG[name]
    if tuple(dimensions) not in definition.dimension_sets:
        raise ValueError(f"{name} is not published with dimensions {tuple(dimensions)}")
    row: list = [NAMESPACE, name]
    for key, value in dimensions.items():
        row += [key, value]
    row.append({"stat": stat, "label": label or name})
    return row


def _search(name: str, by: tuple[str, ...], stat: str, where: dict[str, str] | None = None) -> list:
    """One line per value of the `by` dimensions, e.g. per capability."""
    definition = CATALOG[name]
    if by not in definition.dimension_sets:
        raise ValueError(f"{name} is not published with dimensions {by}")
    filters = "".join(f' {key}="{value}"' for key, value in (where or {}).items())
    schema = ",".join(by)
    return [
        [
            {
                "expression": (
                    f"SEARCH('{{{NAMESPACE},{schema}}} MetricName=\"{name}\"{filters}', "
                    f"'{stat}', {PERIOD})"
                ),
                "label": name,
            }
        ]
    ]


def _widget(title: str, metrics: list, *, x: int, y: int, width: int = 12) -> dict:
    return {
        "type": "metric",
        "x": x,
        "y": y,
        "width": width,
        "height": 6,
        "properties": {
            "title": title,
            "view": "timeSeries",
            "region": "${AWS::Region}",
            "period": PERIOD,
            "metrics": metrics,
        },
    }


def _text(markdown: str, *, y: int) -> dict:
    return {
        "type": "text",
        "x": 0,
        "y": y,
        "width": 24,
        "height": 2,
        "properties": {"markdown": markdown},
    }


def dashboard_body() -> dict:
    """Platform roll-up dashboard. Failure widgets are split by who has to act."""
    by_domain = ("capability", "outcome", "failure_domain")
    widgets = [
        _text("## Task outcomes", y=0),
        _widget(
            "Executions finished by outcome",
            _search("task.executions.finished", ("outcome",), "Sum"),
            x=0,
            y=2,
        ),
        _widget(
            "Execution duration p50 / p95 (succeeded)",
            [
                _metric("task.execution.duration_ms", {"outcome": "succeeded"}, "p50", "p50"),
                _metric("task.execution.duration_ms", {"outcome": "succeeded"}, "p95", "p95"),
            ],
            x=12,
            y=2,
        ),
        _text(
            "## Failures: platform vs downstream dependency\n"
            "`failure_domain=platform` is ours to fix (storage, configuration, internal). "
            "`dependency` is a remote agent, tool or model. `caller` is a rejected request.",
            y=8,
        ),
        _widget(
            "PLATFORM failures by source",
            [
                _metric("failures", {"source": source, "failure_domain": "platform"}, "Sum", source)
                for source in ("api", "step", "a2a", "tool", "model", "gateway")
            ],
            x=0,
            y=10,
        ),
        _widget(
            "DEPENDENCY failures by source",
            [
                _metric(
                    "failures", {"source": source, "failure_domain": "dependency"}, "Sum", source
                )
                for source in ("step", "a2a", "tool", "model", "gateway")
            ],
            x=12,
            y=10,
        ),
        _widget(
            "Platform failures by capability and API operation",
            [
                *_search("step.attempts", by_domain, "Sum", {"failure_domain": "platform"}),
                *_search(
                    "api.requests",
                    ("operation", "status_class", "failure_domain"),
                    "Sum",
                    {"failure_domain": "platform"},
                ),
            ],
            x=0,
            y=16,
        ),
        _widget(
            "Dependency failures by capability, tool and model role",
            [
                *_search("step.attempts", by_domain, "Sum", {"failure_domain": "dependency"}),
                *_search(
                    "tool.invocations",
                    ("tool", "outcome", "failure_domain"),
                    "Sum",
                    {"failure_domain": "dependency"},
                ),
                *_search(
                    "model.calls",
                    ("model_role", "outcome", "failure_domain"),
                    "Sum",
                    {"failure_domain": "dependency"},
                ),
            ],
            x=12,
            y=16,
        ),
        _widget(
            "Uncertain executions and reconciliations",
            [
                _metric("task.executions.uncertain", {}, "Sum"),
                *_search("step.reconciliations", ("capability", "outcome"), "Sum"),
            ],
            x=0,
            y=22,
        ),
        _widget(
            "Unclassified failures (classify these)",
            [
                *_search("step.attempts", by_domain, "Sum", {"failure_domain": "unclassified"}),
                *_search("a2a.dispatches", by_domain, "Sum", {"failure_domain": "unclassified"}),
            ],
            x=12,
            y=22,
        ),
        _text("## Latency", y=28),
        _widget(
            "A2A dispatch p95 by capability",
            _search("a2a.dispatch.duration_ms", ("capability",), "p95"),
            x=0,
            y=30,
        ),
        _widget(
            "Tool and model call p95",
            [
                *_search("tool.duration_ms", ("tool",), "p95"),
                *_search("model.call.duration_ms", ("model_role",), "p95"),
            ],
            x=12,
            y=30,
        ),
        _text("## Model usage and cost indicators", y=36),
        _widget(
            "Tokens",
            [
                _metric("model.tokens.input", {}, "Sum", "input"),
                _metric("model.tokens.output", {}, "Sum", "output"),
            ],
            x=0,
            y=38,
        ),
        _widget(
            "Recorded cost and budget blocks",
            [
                _metric("model.cost.recorded", {}, "Sum", "recorded cost"),
                _metric("model.budget.exhausted", {}, "Sum", "budget blocks"),
                _metric("model.quota.exhausted", {}, "Sum", "quota blocks"),
                _metric("model.accounting.unknown", {}, "Sum", "unknown accounting"),
            ],
            x=12,
            y=38,
        ),
        _text("## Agents, tools and approvals", y=44),
        _widget(
            "Ready agents per capability",
            _search("capability.agents.ready", ("capability",), "Minimum"),
            x=0,
            y=46,
        ),
        _widget(
            "Gateway tool calls by outcome",
            _search("gateway.tool.calls", ("tool", "outcome", "failure_domain"), "Sum"),
            x=12,
            y=46,
        ),
        _widget(
            "Approval wait p50 / p95 (approved)",
            [
                _metric("approval.wait_ms", {"outcome": "approved"}, "p50", "p50"),
                _metric("approval.wait_ms", {"outcome": "approved"}, "p95", "p95"),
            ],
            x=0,
            y=52,
        ),
        _widget(
            "Telemetry dropped",
            _search("telemetry.dropped", ("source",), "Maximum"),
            x=12,
            y=52,
        ),
    ]
    return {"widgets": widgets}


def _alarm(
    description: str,
    name: str,
    dimensions: dict[str, str],
    *,
    stat: str = "Sum",
    threshold: float = 1,
    comparison: str = "GreaterThanOrEqualToThreshold",
    periods: int = 1,
    missing: str = "notBreaching",
) -> dict:
    definition = CATALOG[name]
    if tuple(dimensions) not in definition.dimension_sets:
        raise ValueError(f"{name} is not published with dimensions {tuple(dimensions)}")
    properties = {
        "AlarmDescription": description,
        "Namespace": NAMESPACE,
        "MetricName": name,
        "Dimensions": [{"Name": key, "Value": value} for key, value in dimensions.items()],
        "Period": PERIOD,
        "EvaluationPeriods": periods,
        "Threshold": threshold,
        "ComparisonOperator": comparison,
        "TreatMissingData": missing,
        "AlarmActions": [{"Ref": "AlarmTopicArn"}],
    }
    properties["ExtendedStatistic" if stat.startswith("p") else "Statistic"] = stat
    return {"Type": "AWS::CloudWatch::Alarm", "Properties": properties}


def alarms_template() -> dict:
    """Starting thresholds. They are parameters of an operator's judgement, not SLOs."""
    return {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": "AI-DLC platform alarms and dashboard generated from the metric catalog.",
        "Parameters": {
            "AlarmTopicArn": {
                "Type": "String",
                "Description": "SNS topic that receives alarm notifications.",
            },
            "DashboardName": {"Type": "String", "Default": "ai-dlc-platform"},
        },
        "Resources": {
            **{
                f"PlatformFailures{source.title()}": _alarm(
                    f"{source} operations failing for platform reasons "
                    "(storage, configuration, internal). Ours to fix.",
                    "failures",
                    {"source": source, "failure_domain": "platform"},
                    threshold=3,
                )
                for source in ("api", "step", "a2a")
            },
            **{
                f"DependencyFailures{source.title()}": _alarm(
                    f"{source} calls failing in a downstream dependency "
                    "(remote agent, tool or model).",
                    "failures",
                    {"source": source, "failure_domain": "dependency"},
                    threshold=10,
                )
                for source in ("step", "a2a", "tool", "model", "gateway")
            },
            "UnclassifiedFailures": _alarm(
                "Failures with an error code the platform does not classify yet.",
                "failures",
                {"source": "step", "failure_domain": "unclassified"},
            ),
            "UncertainExecutions": _alarm(
                "Executions whose remote outcome is unknown; they wait for reconciliation.",
                "task.executions.uncertain",
                {},
                threshold=5,
            ),
            "ModelBudgetExhausted": _alarm(
                "Model calls blocked because a budget is exhausted.",
                "model.budget.exhausted",
                {},
            ),
            "ModelAccountingUnknown": _alarm(
                "Model usage or cost could not be determined; cost indicators are incomplete.",
                "model.accounting.unknown",
                {},
                threshold=5,
            ),
            "SlowApprovals": _alarm(
                "p95 time from approval request to approval exceeds four hours.",
                "approval.wait_ms",
                {"outcome": "approved"},
                stat="p95",
                threshold=4 * 60 * 60 * 1000,
                comparison="GreaterThanThreshold",
            ),
            **{
                f"NoReadyAgent{capability.title().replace('_', '')}": _alarm(
                    f"No enabled, healthy agent is registered for {capability}.",
                    "capability.agents.ready",
                    {"capability": capability},
                    stat="Minimum",
                    threshold=1,
                    comparison="LessThanThreshold",
                    periods=2,
                    missing="breaching",
                )
                for capability in CAPABILITIES
            },
            **{
                f"TelemetryDropped{source.title()}": _alarm(
                    f"The {source} telemetry path is dropping data.",
                    "telemetry.dropped",
                    {"source": source},
                    stat="Maximum",
                )
                for source in ("spans", "metrics", "observers", "audit")
            },
            "Dashboard": {
                "Type": "AWS::CloudWatch::Dashboard",
                "Properties": {
                    "DashboardName": {"Ref": "DashboardName"},
                    "DashboardBody": {"Fn::Sub": _json(dashboard_body())},
                },
            },
        },
    }


def _json(value: dict) -> str:
    import json

    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _capabilities() -> tuple[str, ...]:
    from ai_dlc.domain.identity import Capability

    return tuple(item.value for item in Capability)


CAPABILITIES = _capabilities()
