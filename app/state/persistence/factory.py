from .store import SqliteStore


def create_stores(settings):
    store = SqliteStore(settings.database_path(), workspace=settings.workspace_path())
    return store, store
