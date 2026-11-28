# Fixture for tests/test_offline_plan.py.
# `terraform plan` needs no AWS access here: the keys are dummies, the provider's
# login checks are off, every resource is new and there are no data sources.
# Adding a `data` block or a remote backend would break that.

terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.0"
    }
  }
}

provider "aws" {
  region                      = "ap-southeast-2"
  access_key                  = "test"
  secret_key                  = "test"
  skip_credentials_validation = true
  skip_requesting_account_id  = true
  skip_metadata_api_check     = true
}

resource "aws_vpc" "main" {
  cidr_block = "10.0.0.0/16"
}

resource "aws_vpc" "shared" {
  cidr_block = "10.1.0.0/16"
}

resource "aws_subnet" "public" {
  vpc_id     = aws_vpc.main.id
  cidr_block = "10.0.1.0/24"
}

resource "aws_security_group" "web" {
  name   = "web"
  vpc_id = aws_vpc.main.id

  ingress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["10.0.0.0/8", "192.168.0.0/16"]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_eip" "nat" {
  domain = "vpc"
}

# The subnet does not exist yet, so the check assumes the busiest AZ.
resource "aws_nat_gateway" "main" {
  allocation_id = aws_eip.nat.id
  subnet_id     = aws_subnet.public.id
}

# 300 is above the fake account's 200, so the apply would open an increase request.
resource "aws_servicequotas_service_quota" "nacls_per_vpc" {
  service_code = "vpc"
  quota_code   = "L-B4A6D682" # Network ACLs per VPC
  value        = 300
}

resource "aws_instance" "app" {
  ami           = "ami-12345678"
  instance_type = "m5.2xlarge"
  subnet_id     = aws_subnet.public.id
}
