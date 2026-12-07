# Retired automation

The row-45 iad-ci automation is retired as of 2026-12-07. The six scheduled
workflows and the parity hook in this directory are retained only as historical
source until the declarative-config owner removes the
`brand-kit-automation-iad-ci` Application (RETIRED). They must not be ported to the
ardenone-cluster `ci` lane; lane health is covered by `ci-lane-canary`.

The manual `brand-kit-ci` WorkflowTemplate is a separate move-list decision.
The declarative-config owner must add it to row 45 and either retire it with
this Application or arrange a separate `node-verify`/`ci-generic` migration.
