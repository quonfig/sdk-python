"""CI guard: the X-Wing capability probe must say yes where CI says it must.

Every X-Wing vector test in ``test_qf2_vectors.py`` is skipped when
``_xwing.available()`` is False, and the generated
``tests/integration/test_secrets_qf2.py`` switches to its no-X-Wing branch. So a
runner or cryptography wheel without ML-KEM would turn those tests into skips
and CI would stay green. ``.github/workflows/test.yaml`` sets
``QUONFIG_REQUIRE_XWING=1``; with it set, this test fails unless the probe says
yes. Without it (a developer machine, a consumer's runtime) the test is skipped,
because a runtime without X-Wing is supported (spec 9.4, ``unsupported_runtime``).
"""

from __future__ import annotations

import os

import pytest

from quonfig import _xwing


def test_xwing_available_when_required() -> None:
    if os.environ.get("QUONFIG_REQUIRE_XWING") != "1":
        pytest.skip("QUONFIG_REQUIRE_XWING is not set; X-Wing support is optional here")
    assert _xwing.available(), (
        "QUONFIG_REQUIRE_XWING=1 but this runtime cannot perform X-Wing "
        f"({_xwing.unavailable_reason()}); the qf2 vector tests would be skipped"
    )
