"""Evidence volume I/O, byte inspection and hashes. No ledger queries."""
import base64
import hashlib
import json
from pathlib import Path
import re


def register(db, root):
    folder = Path(root) / "evidence"

    def prepare():
        if folder.is_symlink():
            raise ValueError("invalid evidence directory")
        folder.mkdir(mode=0o700, exist_ok=True)

    def inspect(sha, ext):
        if not re.fullmatch("[a-f0-9]{64}", sha or "") or not re.fullmatch("[a-z0-9]{1,5}", ext or ""):
            return None
        path = folder / sha[:2] / (sha + "." + ext)
        if folder.is_symlink() or path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            return None
        try:
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError:
            return None
        return str(path) if digest == sha else ""

    def paths():
        files = []
        if folder.is_dir() and not folder.is_symlink():
            for p in sorted(folder.rglob("*")):
                if not p.is_symlink() and p.is_file():
                    files.append(str(p.relative_to(folder)))
        return json.dumps(files)

    def image_header(data):
        try:
            raw = base64.b64decode(data, validate=True)
        except (ValueError, TypeError):
            return ""
        return str(len(raw)) + ":" + raw[:12].hex()

    db.create_function("ev_prepare", 0, prepare)
    db.create_function("ev_inspect", 2, inspect)
    db.create_function("ev_paths", 0, paths)
    db.create_function("ev_header", 1, image_header)
    db.create_function("ev_sha1", 1, lambda value: hashlib.sha1(value.encode()).hexdigest())
