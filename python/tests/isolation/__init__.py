"""The isolation suite (C3 R3 Task 12): three workspaces with marker names (A and B in one organization, C in another),
rows in every tenant table, and checks that prove no data crosses them.

Every check reports a `Result` (`report.py`: area, table_or_route, foreign_count); the suite fails on any non-zero count
and on any route, tenant table, stream, cache family or queue that has no result. The checks live in `checks_*.py`
(the test files call them; demo/c3/workspace_isolation.py calls the same ones), the world in `seed.py`."""
