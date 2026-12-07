"""Adaptador SQLite local con una pequeña API compatible con PyMongo.

Se usa exclusivamente en desarrollo local. En Render la aplicación utiliza
MongoDB Atlas y el mismo código de rutas/plantillas.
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
    def __init__(self, inserted_id): self.inserted_id = inserted_id


class InsertManyResult:
    def __init__(self, inserted_ids): self.inserted_ids = inserted_ids


class UpdateResult:
    def __init__(self, matched_count=0, modified_count=0, upserted_id=None):
        self.matched_count = matched_count
        self.modified_count = modified_count
        self.upserted_id = upserted_id


class DeleteResult:
    def __init__(self, deleted_count=0): self.deleted_count = deleted_count


def _get_path(document, path):
    current = document
    for part in path.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return _MISSING
    return current


def _matches(document, query):
    if not query:
        return True
    for key, expected in query.items():
        if key == "$or":
            if not any(_matches(document, branch) for branch in expected): return False
            continue
        if key == "$and":
            if not all(_matches(document, branch) for branch in expected): return False
            continue
        actual = _get_path(document, key)
        if isinstance(expected, dict) and any(str(k).startswith("$") for k in expected):
            for op, operand in expected.items():
                if op == "$exists":
                    if (actual is not _MISSING) != bool(operand): return False
                elif op == "$lt":
                    if actual is _MISSING or actual is None or not actual < operand: return False
                elif op == "$lte":
                    if actual is _MISSING or actual is None or not actual <= operand: return False
                elif op == "$gt":
                    if actual is _MISSING or actual is None or not actual > operand: return False
                elif op == "$gte":
                    if actual is _MISSING or actual is None or not actual >= operand: return False
                elif op == "$ne":
                    if actual is not _MISSING and actual == operand: return False
                elif op == "$in":
                    if actual is _MISSING or actual not in operand: return False
                elif op == "$nin":
                    if actual is not _MISSING and actual in operand: return False
                else:
                    raise NotImplementedError(f"Operador SQLite no implementado: {op}")
        elif actual is _MISSING or actual != expected:
            return False
    return True


def _set_path(document, path, value):
    parts = path.split(".")
    target = document
    for part in parts[:-1]:
        if not isinstance(target.get(part), dict): target[part] = {}
        target = target[part]
    target[parts[-1]] = deepcopy(value)


def _apply_update(document, update, inserting=False):
    if not any(str(k).startswith("$") for k in update):
        keep_id = document.get("_id")
        document.clear(); document.update(deepcopy(update))
        if keep_id is not None: document.setdefault("_id", keep_id)
        return
    if inserting:
        for path, value in update.get("$setOnInsert", {}).items(): _set_path(document, path, value)
    for path, value in update.get("$set", {}).items(): _set_path(document, path, value)
    for path, value in update.get("$inc", {}).items():
        value_now = _get_path(document, path)
        if value_now is _MISSING or value_now is None: value_now = 0
        _set_path(document, path, value_now + value)
    for path, value in update.get("$push", {}).items():
        current = _get_path(document, path)
        if current is _MISSING or current is None: current = []
        current = list(current); current.append(deepcopy(value)); _set_path(document, path, current)
    for path, value in update.get("$unset", {}).items():
        parts = path.split("."); target = document
        for part in parts[:-1]: target = target.get(part, {})
        if isinstance(target, dict): target.pop(parts[-1], None)


def _sort_value(value):
    if value is _MISSING or value is None: return (0, "")
    if hasattr(value, "timestamp"):
        try: return (1, value.timestamp())
        except Exception: pass
    if isinstance(value, (int, float)): return (1, value)
    return (1, str(value).casefold())


class LocalCursor:
    def __init__(self, documents): self.documents = documents
    def sort(self, key, direction=1):
        fields = key if isinstance(key, list) else [(key, direction)]
        for field, order in reversed(fields):
            self.documents.sort(key=lambda doc: _sort_value(_get_path(doc, field)), reverse=(order < 0))
        return self
    def limit(self, count):
        if count and count > 0: self.documents = self.documents[:count]
        return self
    def __iter__(self): return iter(self.documents)
    def __len__(self): return len(self.documents)


class _Transaction:
    def __init__(self, client): self.client = client
    def __enter__(self):
        self.client._lock.acquire()
        try:
            if self.client._depth == 0: self.client._conn.execute("BEGIN IMMEDIATE")
            self.client._depth += 1
            return self
        except Exception:
            self.client._lock.release(); raise
    def __exit__(self, exc_type, exc, tb):
        self.client._depth -= 1
        try:
            if self.client._depth == 0:
                self.client._conn.commit() if exc_type is None else self.client._conn.rollback()
        finally:
            self.client._lock.release()
        return False


class _Session:
    def __init__(self, client): self.client = client
    def __enter__(self): return self
    def __exit__(self, exc_type, exc, tb): return False
    def start_transaction(self): return _Transaction(self.client)


class LocalMongoClient:
    def __init__(self, path=None):
        default = Path(__file__).resolve().parent / "instance" / "biblioteca.local.sqlite3"
        self.path = Path(path or os.getenv("LOCAL_DB_PATH", str(default))).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock(); self._depth = 0
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=25)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=25000")
        self._conn.execute("""CREATE TABLE IF NOT EXISTS local_documents (
            collection_name TEXT NOT NULL, document_id TEXT NOT NULL, payload BLOB NOT NULL,
            PRIMARY KEY(collection_name, document_id))""")
        self._conn.commit()
    def __getitem__(self, name): return LocalDatabase(self, name)
    def start_session(self): return _Session(self)
    def close(self):
        with self._lock:
            if self._depth == 0: self._conn.commit()
            self._conn.close()


class LocalDatabase:
    def __init__(self, client, name): self.client, self.name = client, name
    def __getitem__(self, name): return LocalCollection(self.client, f"{self.name}.{name}")
    def __getattr__(self, name):
        if name.startswith("_"): raise AttributeError(name)
        return self[name]


class LocalCollection:
    def __init__(self, client, name):
        self.client, self.name = client, name
        self._unique_indexes = []

    def create_index(self, keys, unique=False, sparse=False, **kwargs):
        if unique:
            fields = tuple(k for k, _ in keys) if isinstance(keys, list) else (keys,)
            spec = (fields, bool(sparse))
            if spec not in self._unique_indexes: self._unique_indexes.append(spec)
            self._check_all_unique()
        return kwargs.get("name", "local_index")

    def _all(self):
        rows = self.client._conn.execute("SELECT payload FROM local_documents WHERE collection_name=?", (self.name,)).fetchall()
        return [pickle.loads(row[0]) for row in rows]

    def _check_unique(self, candidate, exclude_id=None):
        for fields, sparse in self._unique_indexes:
            values = tuple(_get_path(candidate, field) for field in fields)
            if sparse and any(v is _MISSING for v in values): continue
            for old in self._all():
                if exclude_id is not None and old.get("_id") == exclude_id: continue
                old_values = tuple(_get_path(old, field) for field in fields)
                if sparse and any(v is _MISSING for v in old_values): continue
                if values == old_values: raise DuplicateKeyError(f"Índice único duplicado en {self.name}: {fields}")

    def _check_all_unique(self):
        docs = self._all()
        for index, doc in enumerate(docs):
            for other in docs[index + 1:]:
                for fields, sparse in self._unique_indexes:
                    a = tuple(_get_path(doc, f) for f in fields); b = tuple(_get_path(other, f) for f in fields)
                    if sparse and (any(v is _MISSING for v in a) or any(v is _MISSING for v in b)): continue
                    if a == b: raise DuplicateKeyError(f"Índice único duplicado en {self.name}: {fields}")

    def _save(self, doc):
        doc = deepcopy(doc); doc.setdefault("_id", ObjectId())
        self._check_unique(doc, exclude_id=doc["_id"])
        payload = sqlite3.Binary(pickle.dumps(doc, protocol=pickle.HIGHEST_PROTOCOL))
        self.client._conn.execute("INSERT INTO local_documents(collection_name,document_id,payload) VALUES(?,?,?) ON CONFLICT(collection_name,document_id) DO UPDATE SET payload=excluded.payload", (self.name, str(doc["_id"]), payload))
        if self.client._depth == 0: self.client._conn.commit()
        return doc["_id"]

    def find(self, query=None, *args, **kwargs):
        with self.client._lock: return LocalCursor([deepcopy(d) for d in self._all() if _matches(d, query)])
    def find_one(self, query=None, *args, **kwargs):
        with self.client._lock:
            for d in self._all():
                if _matches(d, query): return deepcopy(d)
        return None
    def insert_one(self, document, *args, **kwargs):
        with self.client._lock:
            doc = deepcopy(document); doc.setdefault("_id", ObjectId())
            return InsertOneResult(self._save(doc))
    def insert_many(self, documents, *args, **kwargs):
        ids = [self.insert_one(doc).inserted_id for doc in documents]
        return InsertManyResult(ids)
    def update_one(self, query, update, upsert=False, *args, **kwargs):
        with self.client._lock:
            for d in self._all():
                if _matches(d, query):
                    before = deepcopy(d); _apply_update(d, update); self._save(d)
                    return UpdateResult(1, int(before != d))
            if not upsert: return UpdateResult()
            seed = {}
            for key, val in query.items():
                if not key.startswith("$") and not (isinstance(val, dict) and any(str(k).startswith("$") for k in val)):
                    _set_path(seed, key, val)
            seed.setdefault("_id", ObjectId()); _apply_update(seed, update, inserting=True)
            return UpdateResult(0, 0, self._save(seed))
    def find_one_and_update(self, query, update, return_document=False, *args, **kwargs):
        with self.client._lock:
            for d in self._all():
                if _matches(d, query):
                    before = deepcopy(d); _apply_update(d, update); self._save(d)
                    return deepcopy(d if bool(return_document) else before)
        return None
    def delete_one(self, query, *args, **kwargs):
        with self.client._lock:
            for d in self._all():
                if _matches(d, query):
                    self.client._conn.execute("DELETE FROM local_documents WHERE collection_name=? AND document_id=?", (self.name, str(d["_id"])))
                    if self.client._depth == 0: self.client._conn.commit()
                    return DeleteResult(1)
        return DeleteResult(0)
    def delete_many(self, query=None, *args, **kwargs):
        ids = [d["_id"] for d in self.find(query)]
        for _id in ids: self.delete_one({"_id": _id})
        return DeleteResult(len(ids))
    def count_documents(self, query=None): return sum(1 for _ in self.find(query))
