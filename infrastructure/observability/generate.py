"""Regenerate the checked-in CloudWatch dashboard and alarm definitions. Deploys nothing."""

import json
from pathlib import Path

from ai_dlc.adapters.observability.cloudwatch import alarms_template, dashboard_body

here = Path(__file__).parent
for name, content in (("dashboard.json", dashboard_body()), ("alarms.json", alarms_template())):
    path = here / name
    path.write_text(json.dumps(content, indent=2) + "\n")
    print(path)
