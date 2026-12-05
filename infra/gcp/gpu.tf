# Optional GPU node pool for the LLM-serving lab (Days 20-21).
# Off by default, so a normal `terraform apply` creates no GPU and costs nothing extra.
# Turn it on for a lab session only:
#   terraform plan -var enable_gpu_pool=true -out=tfplan && terraform apply tfplan
# The pool sets an explicit nvidia.com/gpu=present:NoSchedule taint. On Day 21 the GPU node came up with
# no taint at all, so ordinary pods could have been scheduled onto the expensive node; now only pods that
# tolerate the taint (and request nvidia.com/gpu) can run there.

variable "enable_gpu_pool" {
  description = "Create a single Spot GPU node for LLM serving labs. Destroy after each session."
  type        = bool
  default     = false
}

variable "gpu_machine_type" {
  description = "G2 machine type; g2-standard-4 has 1 NVIDIA L4 (24 GB), 4 vCPUs and 16 GB RAM."
  type        = string
  default     = "g2-standard-4"
}

variable "gpu_type" {
  description = "Accelerator type attached to each GPU node."
  type        = string
  default     = "nvidia-l4"
}

resource "google_container_node_pool" "gpu" {
  count      = var.enable_gpu_pool ? 1 : 0
  name       = "gpu-pool"
  cluster    = google_container_cluster.primary.name
  location   = var.zone
  node_count = 1

  node_config {
    machine_type    = var.gpu_machine_type
    spot            = true
    disk_size_gb    = 100 # vLLM GPU image and model cache need more than the default pool's 50 GB
    disk_type       = "pd-balanced"
    service_account = google_service_account.nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    guest_accelerator {
      type  = var.gpu_type
      count = 1
      gpu_driver_installation_config {
        gpu_driver_version = "LATEST" # GKE installs the NVIDIA driver; no DaemonSet needed
      }
    }

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    labels = {
      workload = "llm"
    }

    taint {
      key    = "nvidia.com/gpu"
      value  = "present"
      effect = "NO_SCHEDULE"
    }
  }

  management {
    auto_repair  = true
    auto_upgrade = true
  }

  depends_on = [google_project_iam_member.node_roles]
}
