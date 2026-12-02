"""Operational table definition (AIDLC-60). Describes the table; never creates it."""

TABLE_ATTRIBUTES = ("pk", "sk", "gsi1pk", "gsi1sk", "gsi2pk", "gsi2sk")
GSI1, GSI2 = "gsi1", "gsi2"
MAX_ITEM_BYTES = 400_000
MAX_TRANSACTION_ITEMS = 100
MAX_TRANSACTION_BYTES = 4_000_000
MAX_QUERY_PAGE_BYTES = 1_000_000


def _index(name: str) -> dict:
    return {
        "IndexName": name,
        "KeySchema": [
            {"AttributeName": f"{name}pk", "KeyType": "HASH"},
            {"AttributeName": f"{name}sk", "KeyType": "RANGE"},
        ],
        "Projection": {"ProjectionType": "ALL"},
    }


def table_definition(table_name: str) -> dict:
    """`CreateTable` input for the single operational-state table."""
    if not isinstance(table_name, str) or not table_name.strip():
        raise ValueError("table name required")
    return {
        "TableName": table_name,
        "BillingMode": "PAY_PER_REQUEST",
        "AttributeDefinitions": [
            {"AttributeName": name, "AttributeType": "S"} for name in TABLE_ATTRIBUTES
        ],
        "KeySchema": [
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        "GlobalSecondaryIndexes": [_index(GSI1), _index(GSI2)],
    }


def cloudformation_template(logical_table_name: str = "OperationalStateTable") -> dict:
    """Reviewable template: PITR, encryption, deletion protection and TTL are deployment controls.

    The table name is a stack parameter; this repository does not deploy the stack.
    """
    properties = table_definition("placeholder")
    properties["TableName"] = {"Ref": "TableName"}
    properties.update(
        {
            "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": True},
            "SSESpecification": {"SSEEnabled": True, "SSEType": "KMS"},
            "DeletionProtectionEnabled": True,
            "TimeToLiveSpecification": {"AttributeName": "expires_at", "Enabled": True},
        }
    )
    return {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": "AI-DLC operational state table (ADR-006, AIDLC-60).",
        "Parameters": {"TableName": {"Type": "String", "MinLength": 3, "MaxLength": 255}},
        "Resources": {
            logical_table_name: {
                "Type": "AWS::DynamoDB::Table",
                "DeletionPolicy": "Retain",
                "UpdateReplacePolicy": "Retain",
                "Properties": properties,
            }
        },
        "Outputs": {"TableArn": {"Value": {"Fn::GetAtt": [logical_table_name, "Arn"]}}},
    }
