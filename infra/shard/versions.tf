terraform {
  required_version = ">= 1.6"

  required_providers {
    oci = {
      source  = "oracle/oci"
      version = "~> 6.0"
    }
  }
}

# Credentials come from ~/.oci/config, never from this directory.
provider "oci" {
  auth                = "ApiKey"
  config_file_profile = var.oci_config_profile
  region              = var.region
}
