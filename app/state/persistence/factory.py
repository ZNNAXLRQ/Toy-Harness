from .store import SqliteStore


def create_stores(settings):
    store = SqliteStore(settings.database_path())
    return store, store
