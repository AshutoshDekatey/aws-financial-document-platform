module "intake" {
  source      = "../../m2/infra"
  aws_region  = var.aws_region
  account_id  = var.account_id
  run_id      = var.run_id
  ocr_enabled = false
}

locals {
  name      = "adp-m3-${var.run_id}"
  database  = "adp_m3_${var.run_id}"
  bucket    = module.intake.bucket_name
  bucket_arn = "arn:aws:s3:::${local.bucket}"
  table     = "financial_documents"
  log_prefix = "/${local.name}/glue"
  columns = [
    { name = "document_id", type = "string" },
    { name = "vendor", type = "string" },
    { name = "invoice_number", type = "string" },
    { name = "subtotal_minor", type = "bigint" },
    { name = "tax_minor", type = "bigint" },
    { name = "total_minor", type = "bigint" },
    { name = "line_count", type = "int" },
    { name = "ocr_used", type = "boolean" },
    { name = "model_id", type = "string" },
    { name = "source_key", type = "string" }
  ]
}

resource "aws_s3_object" "job_script" {
  bucket      = local.bucket
  key         = "scripts/m3_etl.py"
  source      = "${path.module}/etl.py"
  source_hash = filemd5("${path.module}/etl.py")
}

resource "aws_glue_catalog_database" "curated" {
  name = local.database
}

resource "aws_glue_catalog_table" "documents" {
  name          = local.table
  database_name = aws_glue_catalog_database.curated.name
  table_type    = "EXTERNAL_TABLE"
  parameters    = { EXTERNAL = "TRUE", classification = "parquet" }

  partition_keys {
    name = "invoice_date"
    type = "string"
  }
  partition_keys {
    name = "currency"
    type = "string"
  }

  storage_descriptor {
    location      = "s3://${local.bucket}/curated/"
    input_format  = "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat"
    output_format = "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat"
    ser_de_info {
      name                  = "parquet"
      serialization_library = "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe"
    }
    dynamic "columns" {
      for_each = local.columns
      content {
        name = columns.value.name
        type = columns.value.type
      }
    }
  }
}

resource "aws_cloudwatch_log_group" "glue" {
  for_each          = toset(["error", "output"])
  name              = "${local.log_prefix}/${each.key}"
  retention_in_days = 3
}

resource "aws_iam_role" "glue" {
  name = "${local.name}-glue"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "glue.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy" "glue" {
  name = "sandbox-etl"
  role = aws_iam_role.glue.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:ListBucket", "s3:GetBucketLocation", "s3:ListBucketMultipartUploads"], Resource = local.bucket_arn },
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = ["${local.bucket_arn}/validated/*", "${local.bucket_arn}/scripts/*", "${local.bucket_arn}/staging/*", "${local.bucket_arn}/curated/*", "${local.bucket_arn}/glue-tmp/*"] },
      { Effect = "Allow", Action = ["s3:PutObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"], Resource = ["${local.bucket_arn}/staging/*", "${local.bucket_arn}/curated/*", "${local.bucket_arn}/audit/*", "${local.bucket_arn}/glue-tmp/*"] },
      { Effect = "Allow", Action = ["s3:DeleteObject"], Resource = ["${local.bucket_arn}/staging/*", "${local.bucket_arn}/glue-tmp/*"] },
      { Effect = "Allow", Action = ["glue:GetDatabase", "glue:GetTable", "glue:GetPartition", "glue:GetPartitions", "glue:BatchCreatePartition"], Resource = ["arn:aws:glue:${var.aws_region}:${var.account_id}:catalog", "arn:aws:glue:${var.aws_region}:${var.account_id}:database/${local.database}", "arn:aws:glue:${var.aws_region}:${var.account_id}:table/${local.database}/${local.table}"] },
      { Effect = "Allow", Action = ["glue:GetJob", "glue:GetJobRun", "glue:GetJobRuns"], Resource = "arn:aws:glue:${var.aws_region}:${var.account_id}:job/${local.name}" },
      { Effect = "Allow", Action = ["glue:GetJobBookmark"], Resource = "*" },
      { Effect = "Allow", Action = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"], Resource = ["arn:aws:logs:${var.aws_region}:${var.account_id}:log-group:${local.log_prefix}/*", "arn:aws:logs:${var.aws_region}:${var.account_id}:log-group:${local.log_prefix}/*:*"] }
    ]
  })
}

resource "aws_glue_job" "curate" {
  name              = local.name
  role_arn          = aws_iam_role.glue.arn
  glue_version      = "5.0"
  worker_type       = "G.1X"
  number_of_workers = 2
  timeout           = 10
  max_retries       = 0

  command {
    name            = "glueetl"
    script_location = "s3://${local.bucket}/${aws_s3_object.job_script.key}"
    python_version  = "3"
  }
  execution_property {
    max_concurrent_runs = 1
  }
  default_arguments = {
    "--job-bookmark-option"  = "job-bookmark-enable"
    "--job-language"         = "python"
    "--TempDir"              = "s3://${local.bucket}/glue-tmp/"
    "--custom-logGroup-prefix" = local.log_prefix
    "--enable-spark-ui"      = "false"
    "--enable-metrics"       = "false"
    "--bucket"               = local.bucket
    "--database"             = aws_glue_catalog_database.curated.name
    "--table"                = aws_glue_catalog_table.documents.name
  }
  depends_on = [aws_iam_role_policy.glue, aws_cloudwatch_log_group.glue]
}

resource "aws_athena_workgroup" "analytics" {
  name          = local.name
  force_destroy = true
  configuration {
    enforce_workgroup_configuration    = true
    publish_cloudwatch_metrics_enabled = false
    bytes_scanned_cutoff_per_query     = 10485760
    result_configuration {
      output_location = "s3://${local.bucket}/athena-results/"
      encryption_configuration {
        encryption_option = "SSE_S3"
      }
    }
  }
}

resource "aws_cloudwatch_log_group" "api" {
  name              = "/aws/lambda/${local.name}-status"
  retention_in_days = 3
}

resource "aws_iam_role" "api" {
  name = "${local.name}-api"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "lambda.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy" "api" {
  name = "read-document-status"
  role = aws_iam_role.api.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["dynamodb:GetItem"], Resource = "arn:aws:dynamodb:${var.aws_region}:${var.account_id}:table/${module.intake.table_name}" },
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.api.arn}:*" }
    ]
  })
}

data "archive_file" "api" {
  type        = "zip"
  source_file = "${path.module}/lambda/status.py"
  output_path = "${path.module}/status.zip"
}

resource "aws_lambda_function" "status" {
  function_name    = "${local.name}-status"
  runtime          = "python3.12"
  handler          = "status.lambda_handler"
  role             = aws_iam_role.api.arn
  filename         = data.archive_file.api.output_path
  source_code_hash = data.archive_file.api.output_base64sha256
  memory_size      = 128
  timeout          = 10
  environment {
    variables = { DOCUMENT_TABLE = module.intake.table_name }
  }
  depends_on = [aws_iam_role_policy.api, aws_cloudwatch_log_group.api]
}

resource "aws_apigatewayv2_api" "status" {
  name          = local.name
  protocol_type = "HTTP"
}

resource "aws_apigatewayv2_integration" "status" {
  api_id                 = aws_apigatewayv2_api.status.id
  integration_type       = "AWS_PROXY"
  integration_method     = "POST"
  integration_uri        = aws_lambda_function.status.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "status" {
  api_id             = aws_apigatewayv2_api.status.id
  route_key          = "GET /documents/{document_id}"
  target             = "integrations/${aws_apigatewayv2_integration.status.id}"
  authorization_type = "AWS_IAM"
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.status.id
  name        = "$default"
  auto_deploy = true
  default_route_settings {
    throttling_burst_limit = 10
    throttling_rate_limit  = 5
  }
  depends_on = [aws_apigatewayv2_route.status]
}

resource "aws_lambda_permission" "api" {
  statement_id  = "AllowScopedStatusRoute"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.status.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.status.execution_arn}/*/GET/documents/*"
}

output "bucket_name" {
  value = local.bucket
}
output "api_endpoint" {
  value = aws_apigatewayv2_api.status.api_endpoint
}
output "api_id" {
  value = aws_apigatewayv2_api.status.id
}
output "glue_job" {
  value = aws_glue_job.curate.name
}
output "database" {
  value = aws_glue_catalog_database.curated.name
}
