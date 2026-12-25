"""Streaming primitives for a temporary byte stream and an immutable blob."""
import hashlib
import re

from storage_io import beneath, publish


def register(db, root):
    def put(upload, digest, suffix):
        if not re.fullmatch(r"tmp[a-zA-Z0-9_-]+", upload):
            raise ValueError("invalid temporary name")
        if not re.fullmatch(r"[a-f0-9]{64}", digest) or not re.fullmatch(r"(?:\.[a-z0-9]{1,8})?", suffix):
            raise ValueError("invalid blob name")
        source = beneath(root, ".uploads/" + upload)
        target = beneath(root, f"uploads/{digest[:2]}/{digest}{suffix}")
        with source.open("rb") as data:
            if hashlib.file_digest(data, "sha256").hexdigest() != digest:
                return None
            data.seek(0)
            publish(target, data, digest)
        return str(target)

    db.create_function("records_put", 3, put)
    db.create_function("records_size", 1, lambda path: beneath(root, path).stat().st_size)
