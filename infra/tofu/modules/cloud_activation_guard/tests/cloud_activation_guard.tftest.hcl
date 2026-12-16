run "plan_is_blocked_without_caller_connectivity_proof" {
  command = plan

  expect_failures = [
    terraform_data.cloud_activation_guard,
  ]
}
