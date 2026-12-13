# One configuration for every run. The run is the OpenTofu workspace: its name
# prefixes every resource, and its state lives under terraform.tfstate.d/<run>/,
# so runs never share or overwrite each other's state.
locals {
  shard = terraform.workspace

  nodes = {
    for name, node in var.nodes : name => merge(node, {
      boot_gbs = coalesce(node.boot_gbs, var.boot_volume_gbs)
    })
  }

  tags = {
    shard      = local.shard
    experiment = "true"
  }

  subnet_dns_label = "nodes"

  # Shared with the single-host stack in compose/monitoring.yml.
  monitoring_dir = "${path.module}/../../monitoring"

  cloud_init = {
    for role in ["node", "driver"] : role => templatefile("${path.module}/cloud-init.yml.tftpl", {
      role               = role
      vcn_cidr           = var.vcn_cidr
      monitoring_compose = file("${path.module}/monitoring/compose.yml")
      prometheus_config = templatefile("${path.module}/monitoring/prometheus.yml.tftpl", {
        shard  = local.shard
        nodes  = local.nodes
        domain = "${local.subnet_dns_label}.${local.shard}.oraclevcn.com"
      })
      prometheus_rules    = file("${local.monitoring_dir}/prometheus-rules.yml")
      prometheus_alerts   = file("${path.module}/monitoring/alerts.yml")
      alertmanager_config = file("${path.module}/monitoring/alertmanager.yml")
      grafana_provisioning = {
        for f in fileset("${local.monitoring_dir}/grafana/provisioning", "**") :
        f => file("${local.monitoring_dir}/grafana/provisioning/${f}")
      }
    })
  }
}

resource "oci_identity_compartment" "shard" {
  compartment_id = var.tenancy_ocid
  name           = "f1r3fly-${local.shard}-exp"
  description    = "Short-lived ${local.shard} node-stability experiment"
  enable_delete  = true
  freeform_tags  = local.tags

  lifecycle {
    # The run name is also the VCN's DNS label, which OCI limits to a letter
    # followed by up to 14 letters or digits.
    precondition {
      condition     = local.shard != "default" && can(regex("^[a-z][a-z0-9]{0,14}$", local.shard))
      error_message = "Select a run workspace (TF_WORKSPACE=<run>) named by a lowercase letter and up to 14 lowercase letters or digits; the default workspace is not a run."
    }
  }
}

resource "oci_core_vcn" "shard" {
  compartment_id = oci_identity_compartment.shard.id
  cidr_blocks    = [var.vcn_cidr]
  display_name   = "${local.shard}-vcn"
  dns_label      = local.shard
  freeform_tags  = local.tags
}

resource "oci_core_internet_gateway" "shard" {
  compartment_id = oci_identity_compartment.shard.id
  vcn_id         = oci_core_vcn.shard.id
  display_name   = "${local.shard}-igw"
  freeform_tags  = local.tags
}

resource "oci_core_route_table" "shard" {
  compartment_id = oci_identity_compartment.shard.id
  vcn_id         = oci_core_vcn.shard.id
  display_name   = "${local.shard}-rt"
  freeform_tags  = local.tags

  route_rules {
    destination       = "0.0.0.0/0"
    network_entity_id = oci_core_internet_gateway.shard.id
  }
}

# Node ports are reachable only from inside the VCN, apart from the client
# ports 40401 and 40403. Bring-up and health checks run over SSH against each
# node's own loopback.
resource "oci_core_security_list" "shard" {
  compartment_id = oci_identity_compartment.shard.id
  vcn_id         = oci_core_vcn.shard.id
  display_name   = "${local.shard}-sl"
  freeform_tags  = local.tags

  egress_security_rules {
    destination = "0.0.0.0/0"
    protocol    = "all"
  }

  ingress_security_rules {
    source   = "0.0.0.0/0"
    protocol = "6"
    tcp_options {
      min = 22
      max = 22
    }
  }

  ingress_security_rules {
    source   = var.vcn_cidr
    protocol = "6"
    tcp_options {
      min = 40400
      max = 40405
    }
  }

  # cAdvisor on each node host, scraped by the driver's Prometheus.
  ingress_security_rules {
    source   = var.vcn_cidr
    protocol = "6"
    tcp_options {
      min = 8080
      max = 8080
    }
  }

  # Client access for an off-VCN load driver or explorer: deploys and deploy
  # status on 40401, the status and metrics API on 40403. Listed as two
  # single-port rules rather than one 40401-40403 range, which would also admit
  # the privileged gRPC port. Peer protocol (40400) and discovery (40404) stay
  # VCN-only.
  ingress_security_rules {
    source   = "0.0.0.0/0"
    protocol = "6"
    tcp_options {
      min = 40401
      max = 40401
    }
  }

  ingress_security_rules {
    source   = "0.0.0.0/0"
    protocol = "6"
    tcp_options {
      min = 40403
      max = 40403
    }
  }

  # Path MTU discovery; without it a large message to a peer behind a smaller
  # MTU is dropped with no indication.
  ingress_security_rules {
    source   = "0.0.0.0/0"
    protocol = "1"
    icmp_options {
      type = 3
      code = 4
    }
  }

  ingress_security_rules {
    source   = var.vcn_cidr
    protocol = "1"
    icmp_options {
      type = 3
    }
  }
}

resource "oci_core_subnet" "nodes" {
  compartment_id    = oci_identity_compartment.shard.id
  vcn_id            = oci_core_vcn.shard.id
  cidr_block        = var.subnet_cidr
  display_name      = "${local.shard}-nodes"
  dns_label         = local.subnet_dns_label
  route_table_id    = oci_core_route_table.shard.id
  security_list_ids = [oci_core_security_list.shard.id]
  freeform_tags     = local.tags
}

# for_each rather than count: the daily creation limit rejects a large fraction
# of launches, so an apply is expected to fail partway. Re-applying then creates
# only the instances still missing, and a failure for one node never renumbers
# another.
resource "oci_core_instance" "node" {
  for_each = local.nodes

  compartment_id      = oci_identity_compartment.shard.id
  availability_domain = var.availability_domain
  fault_domain        = "FAULT-DOMAIN-${each.value.fd}"
  display_name        = "${local.shard}-${each.key}"
  shape               = "VM.Standard.E5.Flex"

  shape_config {
    ocpus         = var.ocpus
    memory_in_gbs = var.memory_gbs
  }

  source_details {
    source_type             = "image"
    source_id               = var.image
    boot_volume_size_in_gbs = each.value.boot_gbs
  }

  create_vnic_details {
    subnet_id        = oci_core_subnet.nodes.id
    assign_public_ip = true
    display_name     = each.key
    hostname_label   = each.key
  }

  metadata = {
    ssh_authorized_keys = file(pathexpand(var.ssh_public_key_path))
    user_data           = base64gzip(local.cloud_init.node)
  }

  freeform_tags = merge(local.tags, { role = each.value.role })
}

# Runs the load driver, the fleet watch and Prometheus, off the node hosts so
# none of them competes with a node for CPU or memory. Its scrape targets are
# rendered from var.nodes, so changing the topology replaces the driver.
resource "oci_core_instance" "driver" {
  compartment_id      = oci_identity_compartment.shard.id
  availability_domain = var.availability_domain
  fault_domain        = "FAULT-DOMAIN-1"
  display_name        = "${local.shard}-driver"
  shape               = "VM.Standard.E5.Flex"

  # Twice a node's memory: the load driver holds every deploy's record for the
  # whole run.
  shape_config {
    ocpus         = var.ocpus
    memory_in_gbs = 2 * var.memory_gbs
  }

  source_details {
    source_type             = "image"
    source_id               = var.image
    boot_volume_size_in_gbs = var.boot_volume_gbs
  }

  create_vnic_details {
    subnet_id        = oci_core_subnet.nodes.id
    assign_public_ip = true
    display_name     = "driver"
    hostname_label   = "driver"
  }

  metadata = {
    ssh_authorized_keys = file(pathexpand(var.ssh_public_key_path))
    # Gzipped: the dashboards alone exceed OCI's user-data size limit.
    user_data = base64gzip(local.cloud_init.driver)
  }

  freeform_tags = merge(local.tags, { role = "driver" })
}
