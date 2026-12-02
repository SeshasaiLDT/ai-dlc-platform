"""Regenerate the checked-in operational-state table template. Deploys nothing."""

import json
from pathlib import Path

from ai_dlc.adapters.dynamodb.schema import cloudformation_template

path = Path(__file__).with_name("operational-state-table.json")
path.write_text(json.dumps(cloudformation_template(), indent=2) + "\n")
print(path)
