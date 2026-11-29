import pytest

from csiakron.config import default_config


@pytest.fixture
def site():
    return default_config()
