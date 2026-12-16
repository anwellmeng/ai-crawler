import os
from unittest.mock import patch

import pytest

# Set before analyze.py calls load_dotenv, which never overrides existing
# variables: no test can spend money with the real key from .env.
os.environ["ANTHROPIC_API_KEY"] = "test-key"
os.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:9"


@pytest.fixture(autouse=True)
def _no_dns():
    """No test looks up a real domain. Every one can take mail unless the test says otherwise."""
    from author_crawler import export
    with patch.object(export, "check_domains", return_value={}):
        yield
