import pytest

from shop import Cart


@pytest.fixture
def cart():
    return Cart().add(2, 5)
