import os
from unittest.mock import patch

import pytest

# Set before analyze.py calls load_dotenv, which never overrides existing
# variables: no test can spend money with the real key from .env.
os.environ["ANTHROPIC_API_KEY"] = "test-key"
os.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:9"


@pytest.fixture(autouse=True)
def _no_dns(request):
    """No test looks up a real domain. Every one can take mail unless the test says otherwise.
    mail.check_domains is faked too (the domain cache calls it), except in test_mail.py, which
    tests it with a fake resolver."""
    from author_crawler import export, mail
    with patch.object(export, "check_domains", return_value={}):
        if request.module.__name__.rpartition(".")[2] == "test_mail":
            yield
        else:
            with patch.object(mail, "check_domains", return_value={}):
                yield


@pytest.fixture(autouse=True)
def _no_do_not_email_list(tmp_path):
    """No test reads the real do-not-email list."""
    from author_crawler import suppress
    with patch.object(suppress, "DO_NOT_EMAIL", tmp_path / "no_list" / "do_not_email.csv"):
        yield
