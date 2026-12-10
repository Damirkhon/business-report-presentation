"""Throwaway: proves CI goes red and blocks the merge. Reverted in the next commit."""


def test_ci_goes_red() -> None:
    assert False, "deliberate failure to check that CI blocks merging"
