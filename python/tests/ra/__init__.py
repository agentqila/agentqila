"""The C3 R4 Responses API measure (plan docs/superpowers/plans/2026-10-25-c3-r4-responses-api.md, Task 14).

`measure` runs RM1, RM2, RM3, RM4, RM5, RM8, RM9 and the honesty gate RM10 through the built core and the live proxy
(and, where a gate is another test's, runs that test and reads its verdict); `report` shapes and checks the result.
The harness only measures: every decision it observes is the Rust core's. It reuses the context-types harness
(`ct.measure.Live`, `ct.paired_corpus`) and adds a stateless-Responses rendering of the paired corpus."""
