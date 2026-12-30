locals {
  name = "adp-m1-${var.run_id}"
}

resource "aws_s3_bucket" "documents" {
  bucket        = local.name
  force_destroy = true # Only run-specific, synthetic sandbox data.
}

resource "aws_s3_bucket_ownership_controls" "documents" {
  bucket = aws_s3_bucket.documents.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "documents" {
  bucket                  = aws_s3_bucket.documents.id
  block_public_acls       = true
  ignore_public_acls      = true
  block_public_policy     = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "documents" {
  bucket = aws_s3_bucket.documents.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_cloudwatch_log_group" "ingress" {
  name              = "/aws/lambda/${local.name}"
  retention_in_days = 3
}

resource "aws_iam_role" "ingress" {
  name = local.name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "ingress" {
  name = "ingest-only"
  role = aws_iam_role.ingress.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = "${aws_s3_bucket.documents.arn}/incoming/*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:PutObject"]
        Resource = "${aws_s3_bucket.documents.arn}/receipts/*"
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.ingress.arn}:*"
      }
    ]
  })
}

data "archive_file" "ingress" {
  type        = "zip"
  source_file = "${path.module}/lambda/handler.py"
  output_path = "${path.module}/lambda.zip"
}

resource "aws_lambda_function" "ingress" {
  function_name    = local.name
  role             = aws_iam_role.ingress.arn
  runtime          = "python3.12"
  handler          = "handler.lambda_handler"
  filename         = data.archive_file.ingress.output_path
  source_code_hash = data.archive_file.ingress.output_base64sha256
  memory_size      = 128
  timeout          = 20

  environment {
    variables = {
      DOCUMENT_BUCKET = aws_s3_bucket.documents.id
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.ingress,
    aws_iam_role_policy.ingress,
    aws_s3_bucket_public_access_block.documents,
    aws_s3_bucket_ownership_controls.documents,
    aws_s3_bucket_server_side_encryption_configuration.documents
  ]
}

output "bucket_name" {
  value = aws_s3_bucket.documents.id
}

output "function_name" {
  value = aws_lambda_function.ingress.function_name
}
