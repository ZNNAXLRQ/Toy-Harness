"""Bind a fresh registry to the persisted directory without changing process cwd."""

from pathlib import Path


class WorkspaceTools:
    def __init__(self, root, factory):
        self.root = Path(root).resolve()
        self.factory = factory
        self.default = factory(self.root)

    @property
    def schemas(self):
        return self.default.schemas

    def get(self, name):
        return self.default.get(name)

    def register(self, tool):
        self.default.register(tool)

    async def execute(self, call_id, name, arguments):
        return await self.default.execute(call_id, name, arguments)

    def for_workspace(self, cwd):
        path = Path(cwd).resolve(strict=True)
        return self.default if path == self.root else self.factory(path)
