locals {
  # This is deliberately not a variable; only a reviewed source change can
  # enable cloud operations after caller connectivity and live proof exist.
  cloud_activation_approved = false
}

resource "terraform_data" "cloud_activation_guard" {
  lifecycle {
    precondition {
      condition     = local.cloud_activation_approved
      error_message = "Cloud activation is blocked pending approved viable caller connectivity and recorded live proof."
    }
  }
}
