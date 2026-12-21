import pytest

# The suites' assertions live outside a test_ module: have pytest rewrite them
# too, so a failure shows the values compared.
pytest.register_assert_rewrite("concurrency_limiter_conformance", "remote_provider_conformance")
