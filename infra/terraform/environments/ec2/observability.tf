# Alarms email you; the dashboard is for finding out why. Everything that can
# take the site down or quietly rot (disk, certificate, backups) has an alarm.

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

# --- From outside: can a visitor open the site at all? The only check that
# catches a security group, route, DNS or whole-server failure.

resource "aws_route53_health_check" "site" {
  type              = "HTTPS"
  fqdn              = local.domain
  port              = 443
  resource_path     = "/incidents"
  request_interval  = 30
  failure_threshold = 3
  tags              = { Name = "culprit-site" }
}

resource "aws_sns_topic" "uptime" {
  provider = aws.us_east_1
  name     = "culprit-uptime"
}

resource "aws_sns_topic_subscription" "uptime_email" {
  provider  = aws.us_east_1
  topic_arn = aws_sns_topic.uptime.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

resource "aws_cloudwatch_metric_alarm" "site_down" {
  provider            = aws.us_east_1
  alarm_name          = "culprit-site-down"
  alarm_description   = "The site can't be opened from the internet"
  namespace           = "AWS/Route53"
  metric_name         = "HealthCheckStatus"
  dimensions          = { HealthCheckId = aws_route53_health_check.site.id }
  statistic           = "Minimum"
  period              = 60
  evaluation_periods  = 2
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.uptime.arn]
  ok_actions          = [aws_sns_topic.uptime.arn]
}

# --- From Nginx's access log. Field order is nginx.conf's log_format.

resource "aws_cloudwatch_log_metric_filter" "http_5xx" {
  name           = "culprit-http-5xx"
  log_group_name = aws_cloudwatch_log_group.web.name
  pattern        = "[ip, dash, user, time, request, status=5*, bytes, seconds]"
  metric_transformation {
    namespace = "Culprit"
    name      = "Http5xx"
    value     = "1"
  }
}

# One data point per request, so its sample count is also the traffic.
resource "aws_cloudwatch_log_metric_filter" "request_seconds" {
  name           = "culprit-request-seconds"
  log_group_name = aws_cloudwatch_log_group.web.name
  pattern        = "[ip, dash, user, time, request, status, bytes, seconds]"
  metric_transformation {
    namespace = "Culprit"
    name      = "RequestSeconds"
    value     = "$seconds"
    unit      = "Seconds"
  }
}

locals {
  by_instance = { InstanceId = aws_instance.web.id }
  day         = 86400
  alarms = {
    http-5xx = {
      about  = "5+ server errors in 5 minutes"
      metric = "Http5xx", stat = "Sum", op = "GreaterThanOrEqualToThreshold", threshold = 5
      period = 300, periods = 1, missing = "notBreaching"
    }
    disk = {
      about  = "Root disk over 80%"
      metric = "disk_used_percent", stat = "Maximum", op = "GreaterThanThreshold", threshold = 80
      period = 300, periods = 1, dimensions = local.by_instance
    }
    memory = {
      about  = "Memory over 90% for 10 minutes"
      metric = "mem_used_percent", stat = "Average", op = "GreaterThanThreshold", threshold = 90
      period = 300, periods = 2, dimensions = local.by_instance
    }
    instance-status = {
      about     = "EC2 status check failing"
      namespace = "AWS/EC2"
      metric    = "StatusCheckFailed", stat = "Maximum", op = "GreaterThanThreshold", threshold = 0
      period    = 60, periods = 3, dimensions = local.by_instance
    }
    certificate = {
      about  = "HTTPS certificate expires within 14 days: renewal is failing"
      metric = "CertDaysLeft", stat = "Maximum", op = "LessThanThreshold", threshold = 14
      period = local.day, periods = 1
    }
    backup = {
      about  = "No successful backup for two days"
      metric = "BackupSuccess", stat = "Sum", op = "LessThanThreshold", threshold = 1
      period = local.day, periods = 2, missing = "breaching"
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "server" {
  for_each            = local.alarms
  alarm_name          = "culprit-${each.key}"
  alarm_description   = each.value.about
  namespace           = try(each.value.namespace, "Culprit")
  metric_name         = each.value.metric
  dimensions          = try(each.value.dimensions, {})
  statistic           = each.value.stat
  period              = each.value.period
  evaluation_periods  = each.value.periods
  threshold           = each.value.threshold
  comparison_operator = each.value.op
  treat_missing_data  = try(each.value.missing, "missing")
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]
}

# --- One screen: traffic, errors, latency, saturation, and the error log.

locals {
  id = aws_instance.web.id
  graphs = [
    ["Requests per minute", [["Culprit", "RequestSeconds", { stat = "SampleCount", label = "requests" }]]],
    ["Server errors per minute", [["Culprit", "Http5xx", { stat = "Sum", label = "5xx" }]]],
    ["Response time (seconds)", [["Culprit", "RequestSeconds", { stat = "p50", label = "p50" }], ["Culprit", "RequestSeconds", { stat = "p95", label = "p95" }]]],
    ["CPU, memory, disk (%)", [["AWS/EC2", "CPUUtilization", "InstanceId", local.id], ["Culprit", "mem_used_percent", "InstanceId", local.id], ["Culprit", "disk_used_percent", "InstanceId", local.id]]],
  ]
}

resource "aws_cloudwatch_dashboard" "web" {
  dashboard_name = "culprit"
  dashboard_body = jsonencode({
    widgets = concat(
      [{
        type       = "alarm", x = 0, y = 0, width = 24, height = 3
        properties = { title = "Alarms", alarms = [for a in aws_cloudwatch_metric_alarm.server : a.arn] }
      }],
      [for i, g in local.graphs : {
        type       = "metric", x = (i % 2) * 12, y = 3 + floor(i / 2) * 6, width = 12, height = 6
        properties = { title = g[0], metrics = g[1], region = var.region, period = 60, view = "timeSeries" }
      }],
      [{
        type = "log", x = 0, y = 15, width = 24, height = 6
        properties = {
          title = "Latest Nginx errors", region = var.region, view = "table"
          query = "SOURCE '${local.log_group}' | filter @logStream = 'nginx-error' and @message like /\\[(error|crit|alert|emerg)\\]/ | fields @timestamp, @message | sort @timestamp desc | limit 20"
        }
      }],
    )
  })
}

output "dashboard" {
  value = "https://${var.region}.console.aws.amazon.com/cloudwatch/home?region=${var.region}#dashboards:name=culprit"
}
