"""Keep, check and put back the remote workbench's archive Blob. Runs inside the workbench container: the Blob has no
public network access and only the container's identity can reach it.

    python -m web_test_console.archive_backup save    --blob-url URL --client-id ID
    python -m web_test_console.archive_backup check   --blob-url URL --client-id ID --snapshot TIME
    python -m web_test_console.archive_backup restore --blob-url URL --client-id ID --snapshot TIME

Only the standard library and the Azure SDK are used, so an image without this file can run a pasted copy.
It prints file names, table names and counts, never a row.
"""
import argparse
import contextlib
import sqlite3
import sys
import tarfile
import tempfile
from pathlib import Path


def keys(blob, folder):
    """{(file, table): the primary keys in it} for every journal in the archive; a plain file has no table and no keys.
    A damaged archive or journal raises: reading keys alone would only touch the index and miss a damaged record."""
    found = {}
    with tempfile.TemporaryFile() as raw:
        blob.download_blob(max_concurrency=1).readinto(raw)
        raw.seek(0)
        with tarfile.open(fileobj=raw, mode="r:") as archive:
            for number, member in enumerate(archive):
                path = Path(folder) / str(number)  # never a path taken from the archive
                path.write_bytes(archive.extractfile(member).read())
                if path.read_bytes()[:16] != b"SQLite format 3\0":
                    found[member.name, None] = set()
                    continue
                with contextlib.closing(sqlite3.connect(path)) as db:
                    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise sqlite3.DatabaseError(f"{member.name} is damaged")
                    for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                        columns = db.execute(f'PRAGMA table_info("{table}")').fetchall()
                        key = ", ".join(f'"{column[1]}"' for column in columns if column[5]) or "rowid"
                        found[member.name, table] = set(db.execute(f'SELECT {key} FROM "{table}"'))
                path.unlink()
    return found


def counts(found):
    for (name, table), rows in sorted(found.items(), key=str):
        print(f"{name} {table or '(file)'}: {len(rows)}")


def save(blob):
    snapshot = blob.create_snapshot()["snapshot"]
    print(f"SNAPSHOT {snapshot}")
    return snapshot


def check(kept, blob):
    """True when every record in the snapshot is still in the Blob; records added since are fine."""
    with tempfile.TemporaryDirectory() as old, tempfile.TemporaryDirectory() as new:
        before = keys(kept, old)
        try:
            now = keys(blob, new)
        except (tarfile.TarError, sqlite3.DatabaseError) as error:
            print(f"UNREADABLE: {error}\nRECORDS MISSING")
            return False
    complete = True
    for (name, table), rows in sorted(before.items(), key=str):
        present = now.get((name, table))
        missing = len(rows) if present is None else len(rows - present)
        complete = complete and present is not None and not missing
        print(f"{name} {table or '(file)'}: {len(rows)} -> {'GONE' if present is None else len(present)}, missing {missing}")
    print("COMPLETE" if complete else "RECORDS MISSING")
    return complete


def restore(kept, blob):
    """Take the lease over like a new replica does, keep what is there now, then put the snapshot's bytes back."""
    from azure.core.exceptions import HttpResponseError
    from azure.storage.blob import BlobLeaseClient

    with tempfile.TemporaryFile() as raw, tempfile.TemporaryDirectory() as folder:
        counts(keys(kept, folder))  # an unreadable snapshot stops here, before anything is written
        size = kept.download_blob(max_concurrency=1).readinto(raw)
        raw.seek(0)
        with contextlib.suppress(HttpResponseError):  # there may be no lease to break
            BlobLeaseClient(blob).break_lease(lease_break_period=0)
        lease = BlobLeaseClient(blob)
        lease.acquire(lease_duration=60)
        try:
            print("before restoring, kept the current content:")
            save(blob)
            blob.upload_blob(raw, length=size, overwrite=True, lease=lease)
        finally:
            with contextlib.suppress(HttpResponseError):
                lease.release()
    print("RESTORED")


def main(argv=None):
    from azure.identity import ManagedIdentityCredential
    from azure.storage.blob import BlobClient

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("save", "check", "restore"))
    parser.add_argument("--blob-url", required=True)
    parser.add_argument("--client-id", required=True)
    parser.add_argument("--snapshot")
    args = parser.parse_args(argv)
    if (args.action == "save") == bool(args.snapshot):
        parser.error("check and restore need --snapshot; save makes one")
    credential = ManagedIdentityCredential(client_id=args.client_id)
    blob = BlobClient.from_blob_url(args.blob_url, credential=credential)
    kept = BlobClient.from_blob_url(args.blob_url, credential=credential, snapshot=args.snapshot or save(blob))
    if args.action == "save":
        with tempfile.TemporaryDirectory() as folder:
            counts(keys(kept, folder))
    elif args.action == "check":
        return 0 if check(kept, blob) else 1
    else:
        restore(kept, blob)
    return 0


if __name__ == "__main__":
    sys.exit(main())
