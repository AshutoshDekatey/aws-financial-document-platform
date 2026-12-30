terraform {
  required_version = ">= 1.6.0, < 2.0.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.7"
    }
  }
}

variable "aws_region" {
  type = string
}

variable "account_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "Supply the authorized AWS account ID."
  }
}

variable "run_id" {
  type = string
  validation {
    condition     = can(regex("^[a-f0-9]{16}$", var.run_id))
    error_message = "Use a fresh 16-character lowercase hexadecimal run ID."
  }
}

provider "aws" {
  region              = var.aws_region
  allowed_account_ids = [var.account_id]

  default_tags {
    tags = {
      Project   = "financial-document-platform"
      Milestone = "M3"
      Sandbox   = var.run_id
    }
  }
}
