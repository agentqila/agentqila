"""The C3 R3 context-types measure (plan docs/superpowers/plans/2026-10-23-c3-r3-context-types.md, Task 16).

`paired_corpus` and `types_corpus` generate the corpora (deterministic, nothing random, nothing on disk),
`measure` runs the gates (M1, M2, M5, M6, M9, M10 and the carried measures) through the built core and the live
proxy, `report` shapes and checks the result. The harness only measures: every decision it observes is the Rust
core's."""
