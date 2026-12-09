# Changelog

## 0.1.0

Initial public release preparation:

- Cluster inventory, health, host observations, local comparison, and package simulations.
- Completed-backup freshness checks and guest-snapshot planning/workflows.
- Sequential online QEMU evacuation and baseline placement-restoration plans.
- Node readiness observation and journal-backed Ceph noout ownership.
- Direct and nested SSH with explicit execution, private journals, and no automatic retries.

Read-only paths have limited real-cluster validation. State-changing paths remain
unvalidated on a real cluster; see [validation](docs/validation.md).
