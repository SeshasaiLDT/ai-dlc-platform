# Private PostgreSQL with pgvector for knowledge retrieval.
#
# Aurora Serverless v2, no public endpoint, reachable on 5432 only from the agents' security
# group. The master credential is generated and rotated by RDS in Secrets Manager; nothing in
# the platform reads it. The Data API is enabled so an operator can apply the schema and create
# the read-only role (scripts/deploy/bootstrap-database.sh) without a network path into the VPC.

resource "aws_db_subnet_group" "knowledge" {
  name       = "${local.name}-knowledge"
  subnet_ids = [for subnet in aws_subnet.private : subnet.id]
}

resource "aws_rds_cluster_parameter_group" "knowledge" {
  name_prefix = "${local.name}-knowledge-"
  family      = "aurora-postgresql${split(".", var.db_engine_version)[0]}"

  parameter {
    name  = "rds.force_ssl"
    value = "1"
  }

  parameter {
    name  = "log_connections"
    value = "1"
  }

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_rds_cluster" "knowledge" {
  cluster_identifier              = "${local.name}-knowledge"
  engine                          = "aurora-postgresql"
  engine_mode                     = "provisioned"
  engine_version                  = var.db_engine_version
  database_name                   = "knowledge"
  master_username                 = "aidlc_admin"
  manage_master_user_password     = true
  master_user_secret_kms_key_id   = aws_kms_key.data.arn
  db_subnet_group_name            = aws_db_subnet_group.knowledge.name
  db_cluster_parameter_group_name = aws_rds_cluster_parameter_group.knowledge.name
  vpc_security_group_ids          = [aws_security_group.database.id]
  storage_encrypted               = true
  kms_key_id                      = aws_kms_key.data.arn
  enable_http_endpoint            = true
  backup_retention_period         = 7
  copy_tags_to_snapshot           = true
  deletion_protection             = var.db_deletion_protection
  skip_final_snapshot             = false
  final_snapshot_identifier       = "${local.name}-knowledge-final"
  enabled_cloudwatch_logs_exports = ["postgresql"]

  serverlessv2_scaling_configuration {
    min_capacity = var.db_min_capacity
    max_capacity = var.db_max_capacity
  }
}

resource "aws_rds_cluster_instance" "knowledge" {
  identifier           = "${local.name}-knowledge-1"
  cluster_identifier   = aws_rds_cluster.knowledge.id
  engine               = aws_rds_cluster.knowledge.engine
  engine_version       = aws_rds_cluster.knowledge.engine_version
  instance_class       = "db.serverless"
  db_subnet_group_name = aws_db_subnet_group.knowledge.name
  publicly_accessible  = false
}
