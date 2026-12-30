# Overlay copied into the verified M3 Terraform root by the M4 runner.
# All resources share the run's scope; no SNS email, persistent schedule or automated deploy.
locals {
  ops_name      = "adp-m4-${var.run_id}"
  ops_namespace = "FinancialDocumentSandbox/${var.run_id}"
  intake_name   = "adp-m2-${var.run_id}"
}

resource "aws_cloudwatch_log_metric_filter" "controlled_failure" {
  name           = "${local.ops_name}-glue-failure"
  log_group_name = aws_cloudwatch_log_group.glue["output"].name
  pattern        = "\"M4_CONTROLLED_FAILURE\""
  metric_transformation {
    name      = "GlueControlledFailure"
    namespace = local.ops_namespace
    value     = "1"
  }
}

resource "aws_cloudwatch_metric_alarm" "glue_failure" {
  alarm_name          = "${local.ops_name}-glue-failure"
  alarm_description   = "Observed the synthetic post-publication Glue failure; inspect run and reconcile before retry."
  namespace           = local.ops_namespace
  metric_name         = "GlueControlledFailure"
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  actions_enabled     = false
  depends_on          = [aws_cloudwatch_log_metric_filter.controlled_failure]
}

resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  alarm_name          = "${local.ops_name}-lambda-errors"
  alarm_description   = "A worker invocation failed; inspect Step Functions retry and terminal outcome."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = local.intake_name }
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  actions_enabled     = false
}

resource "aws_cloudwatch_metric_alarm" "workflow_failed" {
  alarm_name          = "${local.ops_name}-workflow-failed"
  alarm_description   = "One or more Standard workflows failed; inspect execution history and review queue."
  namespace           = "AWS/States"
  metric_name         = "ExecutionsFailed"
  dimensions          = { StateMachineArn = module.intake.state_machine_arn }
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  actions_enabled     = false
}

resource "aws_cloudwatch_dashboard" "operations" {
  dashboard_name = local.ops_name
  dashboard_body = jsonencode({
    start = "-PT1H"
    widgets = [
      {
        type = "metric", x = 0, y = 0, width = 12, height = 6
        properties = {
          title = "Worker invocations and errors", view = "timeSeries", region = var.aws_region, stat = "Sum", period = 60
          metrics = [
            ["AWS/Lambda", "Invocations", "FunctionName", local.intake_name],
            ["AWS/Lambda", "Errors", "FunctionName", local.intake_name]
          ]
        }
      },
      {
        type = "metric", x = 12, y = 0, width = 12, height = 6
        properties = {
          title = "Workflow outcomes", view = "timeSeries", region = var.aws_region, stat = "Sum", period = 60
          metrics = [
            ["AWS/States", "ExecutionsSucceeded", "StateMachineArn", module.intake.state_machine_arn],
            ["AWS/States", "ExecutionsFailed", "StateMachineArn", module.intake.state_machine_arn]
          ]
        }
      },
      {
        type = "metric", x = 0, y = 6, width = 12, height = 6
        properties = {
          title = "Review queue backlog", view = "timeSeries", region = var.aws_region, stat = "Maximum", period = 60
          metrics = [["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", "${local.intake_name}-review.fifo"]]
        }
      },
      {
        type = "metric", x = 12, y = 6, width = 12, height = 6
        properties = {
          title = "Observed Glue test failure", view = "timeSeries", region = var.aws_region, stat = "Sum", period = 60
          metrics = [[local.ops_namespace, "GlueControlledFailure"]]
        }
      },
      {
        type = "alarm", x = 0, y = 12, width = 24, height = 3
        properties = {
          title = "Operational alarm states"
          alarms = [aws_cloudwatch_metric_alarm.glue_failure.arn, aws_cloudwatch_metric_alarm.lambda_errors.arn, aws_cloudwatch_metric_alarm.workflow_failed.arn]
        }
      }
    ]
  })
}
