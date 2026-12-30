# The web app on one EC2 instance: Docker + Nginx + HTTPS. The low-cost host
# until EKS (environments/dev) is worth its bill (ADR 0003). Runbook: README.md.
#
# State is local: fine for one operator and a short-lived environment. Lose it
# and `terraform destroy` can't clean up, so keep the directory until then.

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
  region = var.region
  default_tags {
    tags = { Project = "culprit" }
  }
}

# Route 53 publishes health check metrics only in us-east-1.
provider "aws" {
  alias  = "us_east_1"
  region = "us-east-1"
  default_tags {
    tags = { Project = "culprit" }
  }
}

variable "region" {
  type    = string
  default = "ap-south-1"
}

variable "alert_email" {
  description = "Receives CloudWatch alarms (confirm the SNS email once)"
  type        = string
}

variable "domain" {
  description = "Hostname to serve. Empty uses <ip>.sslip.io, which needs no DNS setup"
  type        = string
  default     = ""
}

variable "github_oidc_subject" {
  description = "Who may deploy: only workflows running on main of this repository"
  type        = string
  default     = "repo:Rautcode/Culprit:ref:refs/heads/main"
}

data "aws_caller_identity" "me" {}

locals {
  log_group = "/culprit/web" # also in infra/ec2/cloudwatch-agent.json
  domain    = var.domain != "" ? var.domain : "${replace(aws_eip.web.public_ip, ".", "-")}.sslip.io"
}

# --- Network: one public subnet, no NAT gateway (it would cost more than the server)

resource "aws_vpc" "main" {
  cidr_block           = "10.50.0.0/16"
  enable_dns_hostnames = true
  tags                 = { Name = "culprit" }
}

resource "aws_internet_gateway" "main" {
  vpc_id = aws_vpc.main.id
}

resource "aws_subnet" "public" {
  vpc_id     = aws_vpc.main.id
  cidr_block = "10.50.1.0/24"
  tags       = { Name = "culprit-public" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.main.id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.main.id
  }
  tags = { Name = "culprit-public" }
}

resource "aws_route_table_association" "public" {
  subnet_id      = aws_subnet.public.id
  route_table_id = aws_route_table.public.id
}

# No SSH: access is through SSM, which needs no inbound port.
resource "aws_security_group" "web" {
  name        = "culprit-web"
  description = "HTTP and HTTPS in, everything out"
  vpc_id      = aws_vpc.main.id

  dynamic "ingress" {
    for_each = [80, 443]
    content {
      from_port   = ingress.value
      to_port     = ingress.value
      protocol    = "tcp"
      cidr_blocks = ["0.0.0.0/0"]
    }
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_eip" "web" {
  domain     = "vpc"
  depends_on = [aws_internet_gateway.main]
}

resource "aws_eip_association" "web" {
  instance_id   = aws_instance.web.id
  allocation_id = aws_eip.web.id
}

# --- Server

data "aws_ssm_parameter" "al2023" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
}

locals {
  server_files = "${path.module}/../../../ec2"
  cloud_init = {
    write_files = concat(
      [for f in ["culprit-bootstrap", "culprit-deploy", "culprit-backup", "culprit-cert"] : {
        path        = "/usr/local/bin/${f}"
        permissions = "0755"
        content     = file("${local.server_files}/${f}")
      }],
      [
        { path = "/etc/culprit/nginx.conf", permissions = "0644", content = file("${local.server_files}/nginx.conf") },
        { path = "/etc/culprit/cloudwatch-agent.json", permissions = "0644", content = file("${local.server_files}/cloudwatch-agent.json") },
        { path = "/etc/cron.d/culprit", permissions = "0644", content = file("${local.server_files}/cron") },
        { path = "/etc/culprit.env", permissions = "0644", content = <<-EOT
          AWS_REGION=${var.region}
          ECR_REPO=${aws_ecr_repository.web.repository_url}
          BACKUP_BUCKET=${aws_s3_bucket.backup.id}
          PUBLIC_IP=${aws_eip.web.public_ip}
          DOMAIN=${local.domain}
          DOCKER_LOG_OPTS="--log-driver=awslogs --log-opt awslogs-region=${var.region} --log-opt awslogs-group=${local.log_group} --log-opt awslogs-stream=app"
          EOT
        },
      ]
    )
    # cloud-init's PATH may not include /usr/local/bin.
    runcmd = ["PATH=/usr/local/bin:$PATH culprit-bootstrap"]
  }
}

resource "aws_instance" "web" {
  ami                         = data.aws_ssm_parameter.al2023.insecure_value
  instance_type               = "t3.micro"
  subnet_id                   = aws_subnet.public.id
  vpc_security_group_ids      = [aws_security_group.web.id]
  iam_instance_profile        = aws_iam_instance_profile.web.name
  user_data_base64            = base64gzip("#cloud-config\n${yamlencode(local.cloud_init)}")
  user_data_replace_on_change = true

  root_block_device {
    volume_size = 20
    volume_type = "gp3"
    encrypted   = true
  }

  # IMDSv2 only, one hop: containers can't reach the instance role's credentials.
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  tags = { Name = "culprit-web" }

  lifecycle {
    ignore_changes = [ami] # a new Amazon Linux release must not replace the server
  }
  depends_on = [aws_route_table_association.public, aws_iam_role_policy.web]
}

# --- Image registry and backups. force_* so `terraform destroy` really finishes.

resource "aws_ecr_repository" "web" {
  name                 = "culprit-web"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = true
  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "web" {
  repository = aws_ecr_repository.web.name
  policy = jsonencode({ rules = [{
    rulePriority = 1
    selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
    action       = { type = "expire" }
  }] })
}

resource "aws_s3_bucket" "backup" {
  bucket        = "culprit-backup-${data.aws_caller_identity.me.account_id}"
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "backup" {
  bucket                  = aws_s3_bucket.backup.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "backup" {
  bucket = aws_s3_bucket.backup.id
  rule {
    id     = "expire"
    status = "Enabled"
    filter {}
    expiration {
      days = 30
    }
  }
}

output "url" {
  value = "https://${local.domain}"
}

output "instance_id" {
  value = aws_instance.web.id
}

output "github_deploy_role_arn" {
  description = "Set as the AWS_ROLE_ARN repository variable; this activates deploy.yml"
  value       = aws_iam_role.github_deploy.arn
}
