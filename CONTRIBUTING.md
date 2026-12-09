# Contributing

Keep documentation, comments, help, and messages in English. Use synthetic hosts,
guest IDs, and documentation address space in examples and tests. Never contribute
operational reports, journals, private configuration, keys, or credentials.

For changes, describe the concrete behavior and relevant failure conditions.
Preserve explicit execution, plan revalidation, exclusive private evidence files,
sequential operations, and the absence of automatic retry/cancel/rollback.

Use Python 3.10 or newer. Run from the repository root:

```sh
python3 -m unittest discover -s tests -q
python3 -m compileall -q pve_maint tests bin/pve-maint
./bin/pve-maint --help
```

Tests must not connect to a real PVE cluster, SSH server, or external service.
Use fixtures and local fake subprocesses for transport tests, and clean up child
processes. An OpenSSH `-G` invocation is permitted for local configuration parsing.
Describe untested real-system behavior rather than implying that a mock proves it.
Do not include credentials, private keys, operational reports, or guest
configurations in public issues.
