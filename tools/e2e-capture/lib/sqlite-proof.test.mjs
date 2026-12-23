import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { test } from 'node:test';

import { PRODUCT_ROOT, pythonExecutable } from './paths.mjs';
import { OPEN_STORE_SCRIPT } from './sqlite-proof.mjs';

test('proof reader secures sidecars recreated after the last writer closes', () => {
  const result = spawnSync(pythonExecutable(), ['-S', '-B', '-c', String.raw`
import os
import sqlite3
import sys
import tempfile
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

spec = spec_from_file_location("proof_private_files", Path("app/persistence/private_files.py"))
private_files = module_from_spec(spec)
spec.loader.exec_module(private_files)
private_file_identity = private_files.private_file_identity

# Exercise the reader's Windows path with real SQLite WAL files and the host's
# actual permission checker. The unkeyed fixture needs only Python's stdlib.
if os.name != "nt":
    os.umask(0o022)
with tempfile.TemporaryDirectory() as root:
    filename = Path(root) / "proof.sqlite3"
    sidecars = [Path(f"{filename}{suffix}") for suffix in ("-wal", "-shm")]
    writer = sqlite3.connect(filename)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE proof (value INTEGER)")
    writer.execute("INSERT INTO proof VALUES (1)")
    writer.commit()

    def prepare(path):
        assert path == filename
        for sidecar in sidecars:
            private_file_identity(sidecar)
        writer.close()
        assert not any(sidecar.exists() for sidecar in sidecars)

    def open_read_only(path, key, *, read_only):
        assert read_only
        return sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)

    scope = dict(sys=SimpleNamespace(platform="win32"), Path=Path,
                 create_private_windows_wal_files=prepare, private_file_identity=private_file_identity,
                 open_encrypted_sqlite=open_read_only, database_key=lambda *_: None)
    exec(sys.stdin.read(), scope)
    reader = scope["open_store"](str(filename), "fixture")
    try:
        assert reader.execute("SELECT value FROM proof").fetchone() == (1,)
        for sidecar in sidecars:
            private_file_identity(sidecar, repair_permissions=False)
    finally:
        reader.close()
`], { cwd: PRODUCT_ROOT, input: OPEN_STORE_SCRIPT, encoding: 'utf8' });
  assert.ifError(result.error);
  assert.equal(result.status, 0, result.stderr);
});
