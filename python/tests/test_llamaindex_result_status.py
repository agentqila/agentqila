"""Content-free result status checks without optional framework dependencies."""
import pytest
from context_compiler import embedded_llamaindex as gl


@pytest.mark.parametrize("predicate", [None, lambda raw: None])
def test_governed_framework_error_flag_is_failed_without_reading_content(predicate):
    class Output:
        is_error = True

        @property
        def raw_output(self):
            raise AssertionError("error content must not be inspected")

    class Attempt:
        def failed(self, error):
            self.error = error

        def succeeded(self):
            raise AssertionError("framework failure cannot succeed")

    attempt = Attempt()
    gl._finish(attempt, Output(), predicate)
    assert attempt.error == "other"
