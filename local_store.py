"""Almacén SQLite con interfaz compatible con las operaciones PyMongo usadas por app.py.

Solo se usa en desarrollo local. En Render se conecta MongoDB Atlas. Los documentos
se guardan serializados para conservar ObjectId y datetime sin perder sus tipos.
"""
from __future__ import annotations

import os
import pickle
import sqlite3
import threading
from copy import deepcopy
from pathlib import Path

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

_MISSING = object()


class InsertOneResult:
    def __init__(self, inserted_id):
        self.inserted_id = inserted_id


class InsertManyResult:
    def __init__(self, inserted_ids):
        self.inserted_ids = inserted_ids


class UpdateResult:
    def __init__(self, matched_count=0, modified_count=0, upserted_id=None):
        self.matched_count = matched_count
        self.modified_count = modified_count
        self.upserted_id = upserted_id


class DeleteResult:
    def __init__(self, deleted_count=0):
        self.deleted_count = deleted_count


def _get_path(document, path):
    value = document
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return _MISSING
        value = value[part]
    return value


def _matches(document, query):
    if not query:
        return True
    for key, expected in query.items():
        if key == "$or":
            if not any(_matches(document, item) for item in expected):
                return False
            continue
        if key == "$and":
            if not all(_matches(document, item) for item in expected):
                return False
            continue
        actual = _get_path(document, key)
        if isinstance(expected, dict) and any(str(op).startswith("$") for op in expected):
            for op, operand in expected.items():
                if op == "$exists":
                    if (actual is not _MISSING) != bool(operand):
                        return False
                elif op == "$gt":
                    if actual is _MISSING or actual is None or not actual > operand:
                        return False
                elif op == "$gte":
                    if actual is _MISSING or actual is None or not actual >= operand:
                        return False
                elif op == "$lt":
                    if actual is _MISSING or actual is None or not actual < operand:
                        return False
                elif op == "$lte":
                    if actual is _MISSING or actual is None or not actual <= operand:
                        return False
                elif op == "$ne":
                    if actual is not _MISSING and actual == operand:
                        return False
                elif op == "$in":
                    if actual is _MISSING or actual not in operand:
                        return False
                elif op == "$nin":
                    if actual is not _MISSING and actual in operand:
                        return False
                else:
                    raise NotImplementedError(f"Operador de consulta local no implementado: {op}")
        elif actual is _MISSING or actual != expected:
            return False
    return True


def _set_path(document, path, value):
    parts = path.split(".")
    target = document
    for part in parts[:-1]:
        if not isinstance(target.get(part), dict):
            target[part] = {}
        target = target[part]
    target[parts[-1]] = deepcopy(value)


def _apply_update(document, update, inserting=False):
    if not any(str(key).startswith("$") for key in update):
        old_id = document.get("_id")
        document.clear()
        document.update(deepcopy(update))
        if old_id is not None:
            document.setdefault("_id", old_id)
        return
    if inserting:
        for path, value in update.get("$setOnInsert", {}).items():
            _set_path(document, path, value)
    for path, value in update.get("$set", {}).items():
        _set_path(document, path, value)
    for path, amount in update.get("$inc", {}).items():
        current = _get_path(document, path)
        if current is _MISSING or current is None:
            current = 0
        _set_path(document, path, current + amount)
    for path, value in update.get("$push", {}).items():
        current = _get_path(document, path)
        if current is _MISSING or current is None:
            current = []
        updated = list(current)
        updated.append(deepcopy(value))
        _set_path(document, path, updated)
    for path in update.get("$unset", {}):
        parts = path.split(".")
        target = document
        for part in parts[:-1]:
            target = target.get(part, {})
        if isinstance(target, dict):
            target.pop(parts[-1], None)


def _sort_value(value):
    if value is _MISSING or value is None:
        return (0, "")
    if hasattr(value, "timestamp"):
        try:
            return (1, value.timestamp())
        except Exception:
            pass
    if isinstance(value, (int, float)):
        return (1, value)
    return (1, str(value).casefold())


class LocalCursor:
    def __init__(self, documents):
        self.documents = documents

    def sort(self, key, direction=1):
        fields = key if isinstance(key, list) else [(key, direction)]
        for field, order in reversed(fields):
            self.documents.sort(
                key=lambda item: _sort_value(_get_path(item, field)),
                reverse=order < 0,
            )
        return self

    def limit(self, count):
        if count and count > 0:
            self.documents = self.documents[:count]
        return self

    def __iter__(self):
        return iter(self.documents)

    def __len__(self):
        return len(self.documents)


class _Transaction:
    def __init__(self, client):
        self.client = client

    def __enter__(self):
        self.client._lock.acquire()
        try:
            if self.client._transaction_depth == 0:
                self.client._connection.execute("BEGIN IMMEDIATE")
            self.client._transaction_depth += 1
            return self
        except Exception:
            self.client._lock.release()
            raise

    def __exit__(self, exc_type, exc, tb):
        self.client._transaction_depth -= 1
        try:
            if self.client._transaction_depth == 0:
                if exc_type is None:
                    self.client._connection.commit()
                else:
                    self.client._connection.rollback()
        finally:
            self.client._lock.release()
        return False


class _Session:
    def __init__(self, client):
        self.client = client

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def start_transaction(self):
        return _Transaction(self.client)


class LocalMongoClient:
    def __init__(self, path=None):
        default = Path(__file__).resolve().parent / "instance" / "biblioteca.local.sqlite3"
        self.path = Path(path or os.getenv("LOCAL_DB_PATH", str(default))).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._transaction_depth = 0
        self._connection = sqlite3.connect(str(self.path), check_same_thread=False, timeout=25)
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA busy_timeout=25000")
        self._connection.execute(
            "CREATE TABLE IF NOT EXISTS local_documents ("
            "collection_name TEXT NOT NULL, document_id TEXT NOT NULL, payload BLOB NOT NULL, "
            "PRIMARY KEY(collection_name, document_id))"
        )
        self._connection.commit()

    def __getitem__(self, name):
        return LocalDatabase(self, name)

    def get_database(self, name=None):
        return self[name or os.getenv("MONGO_DB", "biblioteca_db")]

    def start_session(self):
        return _Session(self)

    def close(self):
        with self._lock:
            if self._transaction_depth == 0:
                self._connection.commit()
            self._connection.close()


class LocalDatabase:
    def __init__(self, client, name):
        self.client, self.name = client, name

    def __getitem__(self, name):
        return LocalCollection(self.client, f"{self.name}.{name}")

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return self[name]


class LocalCollection:
    def __init__(self, client, name):
        self.client, self.name = client, name
        self._unique_indexes = []

    def create_index(self, keys, unique=False, sparse=False, **kwargs):
        if unique:
            fields = tuple(k for k, _ in keys) if isinstance(keys, list) else (keys,)
            spec = (fields, bool(sparse))
            if spec not in self._unique_indexes:
                self._unique_indexes.append(spec)
            self._check_all_unique()
        return kwargs.get("name", "local_index")

    def _all(self):
        rows = self.client._connection.execute(
            "SELECT payload FROM local_documents WHERE collection_name=?", (self.name,)
        ).fetchall()
        return [pickle.loads(row[0]) for row in rows]

    def _check_unique(self, candidate, exclude_id=None):
        for fields, sparse in self._unique_indexes:
            values = tuple(_get_path(candidate, field) for field in fields)
            if sparse and any(value is _MISSING for value in values):
                continue
            for old in self._all():
                if exclude_id is not None and old.get("_id") == exclude_id:
                    continue
                other = tuple(_get_path(old, field) for field in fields)
                if sparse and any(value is _MISSING for value in other):
                    continue
                if values == other:
                    raise DuplicateKeyError(f"Índice único duplicado en {self.name}: {fields}")

    def _check_all_unique(self):
        documents = self._all()
        for index, document in enumerate(documents):
            for other in documents[index + 1:]:
                for fields, sparse in self._unique_indexes:
                    a = tuple(_get_path(document, field) for field in fields)
                    b = tuple(_get_path(other, field) for field in fields)
                    if sparse and (any(v is _MISSING for v in a) or any(v is _MISSING for v in b)):
                        continue
                    if a == b:
                        raise DuplicateKeyError(f"Índice único duplicado en {self.name}: {fields}")

    def _save(self, document):
        doc = deepcopy(document)
        doc.setdefault("_id", ObjectId())
        self._check_unique(doc, exclude_id=doc["_id"])
        payload = sqlite3.Binary(pickle.dumps(doc, protocol=pickle.HIGHEST_PROTOCOL))
        self.client._connection.execute(
            "INSERT INTO local_documents(collection_name,document_id,payload) VALUES(?,?,?) "
            "ON CONFLICT(collection_name,document_id) DO UPDATE SET payload=excluded.payload",
            (self.name, str(doc["_id"]), payload),
        )
        if self.client._transaction_depth == 0:
            self.client._connection.commit()
        return doc["_id"]

    def find(self, query=None, *args, **kwargs):
        with self.client._lock:
            return LocalCursor([deepcopy(doc) for doc in self._all() if _matches(doc, query)])

    def find_one(self, query=None, *args, **kwargs):
        with self.client._lock:
            for document in self._all():
                if _matches(document, query):
                    return deepcopy(document)
        return None

    def insert_one(self, document, *args, **kwargs):
        with self.client._lock:
            doc = deepcopy(document)
            doc.setdefault("_id", ObjectId())
            return InsertOneResult(self._save(doc))

    def insert_many(self, documents, ordered=True, *args, **kwargs):
        inserted = []
        with self.client._lock:
            for document in documents:
                inserted.append(self.insert_one(document).inserted_id)
        return InsertManyResult(inserted)

    def update_one(self, query, update, upsert=False, *args, **kwargs):
        with self.client._lock:
            for document in self._all():
                if _matches(document, query):
                    before = deepcopy(document)
                    _apply_update(document, update)
                    self._save(document)
                    return UpdateResult(1, int(before != document))
            if not upsert:
                return UpdateResult()
            seed = {}
            for key, value in query.items():
                if key.startswith("$"):
                    continue
                if isinstance(value, dict) and any(str(op).startswith("$") for op in value):
                    continue
                _set_path(seed, key, value)
            seed.setdefault("_id", ObjectId())
            _apply_update(seed, update, inserting=True)
            return UpdateResult(0, 0, self._save(seed))

    def find_one_and_update(self, query, update, return_document=False, *args, **kwargs):
        with self.client._lock:
            for document in self._all():
                if _matches(document, query):
                    before = deepcopy(document)
                    _apply_update(document, update)
                    self._save(document)
                    return deepcopy(document if bool(return_document) else before)
        return None

    def delete_one(self, query, *args, **kwargs):
        with self.client._lock:
            for document in self._all():
                if _matches(document, query):
                    self.client._connection.execute(
                        "DELETE FROM local_documents WHERE collection_name=? AND document_id=?",
                        (self.name, str(document["_id"])),
                    )
                    if self.client._transaction_depth == 0:
                        self.client._connection.commit()
                    return DeleteResult(1)
        return DeleteResult(0)

    def delete_many(self, query=None, *args, **kwargs):
        documents = list(self.find(query))
        deleted = sum(self.delete_one({"_id": doc["_id"]}).deleted_count for doc in documents)
        return DeleteResult(deleted)

    def count_documents(self, query=None):
        return sum(1 for _ in self.find(query))
