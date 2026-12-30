resource "aws_cloudwatch_log_group" "web" {
  name              = local.log_group
  retention_in_days = 14
}

resource "aws_sns_topic" "alarms" {
  name = "culprit-alarms"
}

resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.alarms.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

resource "aws_cloudwatch_log_metric_filter" "http_5xx" {
  name           = "culprit-http-5xx"
  log_group_name = aws_cloudwatch_log_group.web.name
  # Field order is nginx.conf's log_format.
  pattern = "[ip, dash, user, time, request, status=5*, bytes]"
  metric_transformation {
    namespace = "Culprit"
    name      = "Http5xx"
    value     = "1"
  }
}

# 502s and other server errors, seen by Nginx. A site nobody can reach (security
# group, route) logs nothing here; that needs an external uptime check.
resource "aws_cloudwatch_metric_alarm" "http_5xx" {
  alarm_name          = "culprit-http-5xx"
  alarm_description   = "5+ server errors in 5 minutes"
  namespace           = "Culprit"
  metric_name         = "Http5xx"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 5
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "disk" {
  alarm_name          = "culprit-disk"
  alarm_description   = "Root disk over 80%"
  namespace           = "Culprit"
  metric_name         = "disk_used_percent"
  dimensions          = { InstanceId = aws_instance.web.id }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 80
  comparison_operator = "GreaterThanThreshold"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "status" {
  alarm_name          = "culprit-instance-status"
  alarm_description   = "EC2 status check failing"
  namespace           = "AWS/EC2"
  metric_name         = "StatusCheckFailed"
  dimensions          = { InstanceId = aws_instance.web.id }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 3
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]
}
