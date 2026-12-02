# Observability definitions (AIDLC-65)

`dashboard.json` and `alarms.json` are generated from the metric catalog in
`ai_dlc.application.observability.metrics` by
`ai_dlc.adapters.observability.cloudwatch`. Regenerate after changing the
catalog (with the package installed, `pip install -e '.[dev]'`):

```
python infrastructure/observability/generate.py
```

`tests/test_metrics.py` fails if the checked-in files differ from the generated
ones, or if an alarm or widget references a metric or dimension set the
platform does not publish.

- `alarms.json` is a CloudFormation template: the alarms plus the dashboard.
  Parameters: `AlarmTopicArn` (an existing SNS topic), `DashboardName`.
- `dashboard.json` is the same dashboard body on its own.

**Nothing in this repository deploys these.** No stack, dashboard, alarm or SNS
topic has been created. Thresholds are starting points for an operator to tune,
not agreed service levels.

Metrics reach CloudWatch only when the runtime writes `EmfMetricSink` lines to
a log group processed as Embedded Metric Format; that wiring is deployment
configuration.
