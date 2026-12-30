# Spend alert. Apply this first and destroy it last (or never: it is free).
# Its own state on purpose, so destroying the site can't remove the alarm that
# would tell you something was left running.
#
# It alerts, it does not cap: AWS refreshes billing data a few times a day.

terraform {
  required_version = ">= 1.5"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region = "ap-south-1"
}

variable "alert_email" {
  description = "Where spend alerts go"
  type        = string
}

variable "monthly_limit_usd" {
  type    = number
  default = 10
}

resource "aws_budgets_budget" "monthly" {
  name         = "culprit-monthly"
  budget_type  = "COST"
  time_unit    = "MONTHLY"
  limit_amount = var.monthly_limit_usd
  limit_unit   = "USD"

  # Count real usage: with credits included the budget reads $0 until they run out.
  cost_types {
    include_credit = false
    include_refund = false
  }

  dynamic "notification" {
    for_each = { half = [50, "ACTUAL"], full = [100, "ACTUAL"], forecast = [100, "FORECASTED"] }
    content {
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value[0]
      threshold_type             = "PERCENTAGE"
      notification_type          = notification.value[1]
      subscriber_email_addresses = [var.alert_email]
    }
  }
}
