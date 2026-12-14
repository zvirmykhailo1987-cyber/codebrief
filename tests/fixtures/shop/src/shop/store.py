class Repo:
    def __init__(self, path: str) -> None:
        self.path = path
        self.rows = []

    def save(self, row):
        self.rows.append(row)
        return len(self.rows)

    @property
    def size(self):
        return len(self.rows)

    def __len__(self):
        return self.count()

    def count(self):
        return len(self.rows)


class AuditRepo(Repo):
    def save(self, row):
        super().save(row)
        return self.log(row)

    def log(self, row):
        return row
