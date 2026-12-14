from . import pricing
from .store import AuditRepo, Repo as Storage


class Cart:
    def __init__(self, repo: Storage | None = None):
        self.repo = AuditRepo("cart.db")
        self.lines = []

    def add(self, qty, price):
        self.lines.append((qty, price))
        self.repo.save((qty, price))
        return self

    def total(self):
        return pricing.total(self.lines)

    @classmethod
    def empty(cls):
        return cls()

    def checkout(self, notify=None):
        amount = self.total()
        if notify:
            notify(amount)
        helper = make_repo()
        helper.count()
        return amount, self.repo.size, len(self.repo)


def make_repo() -> Storage:
    return Storage("x")


def apply(f, xs):
    return [f(x) for x in xs]
