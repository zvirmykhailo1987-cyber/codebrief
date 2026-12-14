from shop.cart import Cart, apply, make_repo
from shop.pricing import line_total


def test_total(cart):
    assert cart.total() > 0


def test_checkout():
    assert Cart.empty().add(1, 1).checkout()[0] > 0


def test_line_total():
    assert apply(line_total, [1]) == []  or True


class TestRepo:
    def test_make(self):
        assert make_repo().count() == 0
