"""Private SQL and file transport. The Rattle process owns HTTP and policy."""
import importlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import storage_io


def run(binary, path, *, on_ready=None):
    path = Path(path).resolve(strict=True)
    db = sqlite3.connect(path.as_uri()+'?mode=rw',uri=True,timeout=3,isolation_level=None)
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('PRAGMA trusted_schema=OFF')
    for mod in sorted(Path(__file__).resolve().parent.glob('*_io.py')):
        importlib.import_module(mod.stem).register(db,path.parent)
    transfer = storage_io.Transfer(path.parent)
    with subprocess.Popen(binary if isinstance(binary,list) else [binary], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            if on_ready:
                on_ready(child)
            for line in child.stdout:
                try:
                    sql, *args = line.decode().rstrip("\n").split("\t")
                    if sql == '@statements' and len(args) == 1:
                        # Static SQL only. executescript would commit the caller's transaction.
                        for statement in args[0].split(';'):
                            if statement.strip():
                                db.execute(statement).fetchone()
                        value = ''
                    elif sql.startswith('@'):
                        value = transfer.handle(sql,args,child.stdout,child.stdin)
                        if value is None:
                            continue
                    else:
                        row = db.execute(sql,args).fetchone()
                        value = "" if row is None or row[0] is None else str(row[0])
                    response = "+" + value if not any(c in value for c in "\r\n") else "-"
                except (sqlite3.Error,OSError,ValueError,IndexError):
                    response = "-"
                child.stdin.write((response+'\n').encode())
                child.stdin.flush()
            return child.wait()
        finally:
            transfer.clear()
            db.close()
            if child.poll() is None:
                child.kill()


if __name__ == "__main__":
    if os.environ.get("LESSONS_TEST") != "1" or not os.path.realpath(sys.argv[2]).startswith("/tmp/"):
        sys.exit(4)
    sys.exit(run(*sys.argv[1:]))
