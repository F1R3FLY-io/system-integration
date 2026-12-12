output "shard" {
  value = local.shard
}

output "compartment_id" {
  value = oci_identity_compartment.shard.id
}

# Consumed by scripts/shard-push.sh: role, advertised name and both addresses
# for every node instance.
output "nodes" {
  value = {
    for name, cfg in local.nodes : name => {
      role         = cfg.role
      fault_domain = oci_core_instance.node[name].fault_domain
      advertise    = cfg.advertise
      private_ip   = oci_core_instance.node[name].private_ip
      public_ip    = oci_core_instance.node[name].public_ip
    }
  }
}

# Installed verbatim on every host. Nodes advertise short names, so each one
# must resolve all of them; a node advertising a bare address breaks the client
# path, which cannot remap an address.
output "etc_hosts_block" {
  value = join("\n", [
    for name, cfg in local.nodes :
    format("%-15s %s", oci_core_instance.node[name].private_ip, cfg.advertise)
  ])
}

output "driver" {
  value = {
    private_ip = oci_core_instance.driver.private_ip
    public_ip  = oci_core_instance.driver.public_ip
  }
}

output "ssh_targets" {
  value = {
    for name, cfg in local.nodes : name => "ubuntu@${oci_core_instance.node[name].public_ip}"
  }
}
