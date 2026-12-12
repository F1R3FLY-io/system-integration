variable "tenancy_ocid" {
  description = "Tenancy each run's compartment is created under."
  type        = string
}

variable "oci_config_profile" {
  type    = string
  default = "DEFAULT"
}

variable "region" {
  type    = string
  default = "us-sanjose-1"
}

variable "availability_domain" {
  description = "The region's only AD; its three fault domains are the whole placement budget."
  type        = string
  default     = "fnZP:US-SANJOSE-1-AD-1"
}

# Keys match scripts/shard-setup.sh's role names, so a node's env file and its
# instance are found under the same name: boot, validator<N>, observer<N>.
variable "nodes" {
  description = "One instance per node. boot_gbs overrides boot_volume_gbs for that node."
  type = map(object({
    role      = string
    fd        = number
    advertise = string
    boot_gbs  = optional(number)
  }))
  default = {
    boot       = { role = "boot", fd = 1, advertise = "rnode.bootstrap" }
    validator1 = { role = "validator", fd = 1, advertise = "rnode.validator1" }
    validator2 = { role = "validator", fd = 2, advertise = "rnode.validator2" }
    validator3 = { role = "validator", fd = 3, advertise = "rnode.validator3" }
    validator4 = { role = "validator", fd = 2, advertise = "rnode.validator4" }
    observer1  = { role = "observer", fd = 3, advertise = "rnode.readonly1" }
    observer2  = { role = "observer", fd = 1, advertise = "rnode.readonly2" }
  }

  validation {
    condition     = alltrue([for n in values(var.nodes) : contains(["boot", "validator", "observer"], n.role) && n.fd >= 1 && n.fd <= 3])
    error_message = "Each node needs role boot, validator or observer, and fd 1-3."
  }
}

variable "vcn_cidr" {
  description = "Must not overlap the tenancy's existing VCNs, which are all 10.0.0.0/16."
  type        = string
  default     = "10.1.0.0/16"
}

variable "subnet_cidr" {
  type    = string
  default = "10.1.0.0/24"
}

# Pinned rather than selected by a most-recent data source: the daily creation
# limit spreads provisioning over days, and a newer image appearing mid-way
# would silently give later hosts a different base.
variable "image" {
  description = "Canonical-Ubuntu-22.04-2026.09.18-0"
  type        = string
  default     = "ocid1.image.oc1.us-sanjose-1.aaaaaaaaxerod3cgxljqktj4v2gesy7v2owxwxm5y6qnqjuinkscgujuexpq"
}

variable "ocpus" {
  type    = number
  default = 4
}

variable "memory_gbs" {
  type    = number
  default = 16
}

# shard02 reached 23 GB of chain at ~225k heights, and logging at daily/7 with
# sink=both adds a few GB per node.
variable "boot_volume_gbs" {
  type    = number
  default = 100
}

variable "ssh_public_key_path" {
  type    = string
  default = "~/.ssh/rgb-oracle.pub"
}
