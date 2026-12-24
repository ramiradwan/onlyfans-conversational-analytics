"""Bounded receipts for previously verified generation contents."""

from collections import OrderedDict
from dataclasses import dataclass, replace
import hashlib
import json
from threading import RLock
import time

TRIGGER_DIGEST = '4f8d41483167efa99224beced8dad86e5354268c95d40cd32340375dea39c260'
TRIGGER_DIGESTS = {12: TRIGGER_DIGEST,
    13: '5fc7f7109392c4a934b6494e03c51bae6e83f36f189252449006ad69e543ea16',
    14: '09cd0953848b1457a16ddf52d9afe76cdf283bb459173baee1be4ac1db3e0a39',
    15: '09cd0953848b1457a16ddf52d9afe76cdf283bb459173baee1be4ac1db3e0a39',
    16: '09cd0953848b1457a16ddf52d9afe76cdf283bb459173baee1be4ac1db3e0a39',
    17: 'ed2aa6ac0d8643ccb76e53781fb019617bba9d7a3310742db59e2611634a437d',
    18: 'ed2aa6ac0d8643ccb76e53781fb019617bba9d7a3310742db59e2611634a437d',
    19: 'ed2aa6ac0d8643ccb76e53781fb019617bba9d7a3310742db59e2611634a437d',
    20: 'd64fd7b1089d30a08e87b99168c9075b160f8fac77ba49fcb587f6cc682c1fcf',
    21: 'd64fd7b1089d30a08e87b99168c9075b160f8fac77ba49fcb587f6cc682c1fcf',
    22: '82f8eaf3c79a3c11e88b78bc8bd05ea0b659b64d2b308b275f470c9d1b8c1cd4',
    23: '5058b0b5da2d3a0b5b6eb13688dca9413108f13d1a4ea14237f9f26ed2256172',
    # Catalog 24 adds only an index; all content-tracking triggers are unchanged.
    24: '5058b0b5da2d3a0b5b6eb13688dca9413108f13d1a4ea14237f9f26ed2256172',
    # Catalog 25 is index-only too; schema_version still invalidates old receipts.
    25: '5058b0b5da2d3a0b5b6eb13688dca9413108f13d1a4ea14237f9f26ed2256172',
    26: 'bfde9b3ebee64045f29fc3ad468cebb6273f7bbc2083925cfb27f66d6bda89cc',
    27: 'cecb07ef1e88c5b91de4356f9806cdf27e5d1ff4d396085fb587eb0397600b16',
    28: 'da68337a06aa101b5e9db7f39feb31ed27722200093182dc78d61a32009ac3ab',
    # Catalog 29 adds selection metadata columns; content triggers are unchanged.
    29: 'da68337a06aa101b5e9db7f39feb31ed27722200093182dc78d61a32009ac3ab',
    30: 'e7fbe6a0a251160574b1b6e2b82f96c4f111d460b9a41522e597b01b4d37c31d',
    31: 'e7fbe6a0a251160574b1b6e2b82f96c4f111d460b9a41522e597b01b4d37c31d',
    # Catalog 32 admits chunk encoding without changing tracked SQL or the schema cookie.
    32: 'e7fbe6a0a251160574b1b6e2b82f96c4f111d460b9a41522e597b01b4d37c31d',
    33: 'e077dd7e8af550a789acf1fd1d69fce0177d166284046e1f8d60be5054e8ce1b',
    34: 'd3a8dff0c5d999fc481ed4cbc3118dfb89f22d5753343f325d17181abefb3356',
    35: 'd3a8dff0c5d999fc481ed4cbc3118dfb89f22d5753343f325d17181abefb3356',
    36: 'd3a8dff0c5d999fc481ed4cbc3118dfb89f22d5753343f325d17181abefb3356',
    37: 'd3a8dff0c5d999fc481ed4cbc3118dfb89f22d5753343f325d17181abefb3356',
    38: '34e1fadc8a9557b3ac9dcd7e3c6c8ad82bd6a0f1b8a94ed4a0020a8c832991dc',
    39: '659c8bedd087fce6204e5eadf89b5492fa3a9f58ddc2fb0df74a8fdc5fc4d0d9',
    40: 'c9b5aae83564492effc55a8c986adaeb294f6d752a29746d29ac78cf5b93b44c',
    41: 'c9b5aae83564492effc55a8c986adaeb294f6d752a29746d29ac78cf5b93b44c',
    42: 'c9b5aae83564492effc55a8c986adaeb294f6d752a29746d29ac78cf5b93b44c',
    43: '768a04ccfaacafee8acfacebdd951853c8a7a691255ee7ab0c6851dbeea0b720',
    44: '768a04ccfaacafee8acfacebdd951853c8a7a691255ee7ab0c6851dbeea0b720',
    45: '768a04ccfaacafee8acfacebdd951853c8a7a691255ee7ab0c6851dbeea0b720',
    49: '7754a9106eaebdd4caa7030108e0f5c5c545a83f4fb7a17e1fc4c8d6de91c669',
    50: 'ab8a710fa771250b32e5c3966b4a2748ad5fdacd63f7d6ebfcaf906a4e2ef56c',
    51: 'ab8a710fa771250b32e5c3966b4a2748ad5fdacd63f7d6ebfcaf906a4e2ef56c',
    52: 'ab8a710fa771250b32e5c3966b4a2748ad5fdacd63f7d6ebfcaf906a4e2ef56c',
    53: 'ab8a710fa771250b32e5c3966b4a2748ad5fdacd63f7d6ebfcaf906a4e2ef56c',
    48: '7754a9106eaebdd4caa7030108e0f5c5c545a83f4fb7a17e1fc4c8d6de91c669',
    47: '7754a9106eaebdd4caa7030108e0f5c5c545a83f4fb7a17e1fc4c8d6de91c669',
    46: '7754a9106eaebdd4caa7030108e0f5c5c545a83f4fb7a17e1fc4c8d6de91c669',
}
MAX_RECEIPTS = 8
RECEIPT_SECONDS = 60.0
RECEIPT_HEADER = 40
REPLY_BLOCK = 4096
_VOLATILE = frozenset({'status', 'activation_intent_id', 'witness_sequence',
    'lease_expires_at', 'activated_at', 'retired_at'})


def content_stamp(connection):
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    expected = TRIGGER_DIGESTS.get(version)
    if expected is None:
        return None
    if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        return None
    guards = connection.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'")
    guard_signatures = {name: hashlib.sha256(sql.encode()).hexdigest() for name, sql in guards}
    encoded_guards = json.dumps(guard_signatures, sort_keys=True, separators=(',', ':')).encode()
    guards_digest = ('efb54a0337f84d02820761bcf68447a05cbcaf3ffd96b2601e785f3907c9cd5d' if version == 46
                     else '6a941fc194f32ab3cf8b0e1dda6a1ff4a686b2b596c0e6783f9283247dff18a8')
    if version in (47, 48):
        guards_digest = '630baba25b5d7bc66cba4ddf1e42ca0123d7b61884489fe6910accc198240445'
    if version == 49:
        guards_digest = '8c23d736045f574d1b18df0b3ff2d34966afd9f54028fd8c524838800376b3ed'
    if version == 50:
        guards_digest = 'a9bd7147f6c9595aadc3f91f90693039a76de77d43554f4e27473576b1ebca2b'
    if version in (51, 52):
        guards_digest = 'd625b153887e712cac09e3b6c33fe7ed321c92911972336a680640bd99cc7302'
    if version == 53:
        guards_digest = 'c8ae1963acf8c4aab19506bfb8f354af082cf78317194a558eec6a26ea9252c1'
    if hashlib.sha256(encoded_guards).hexdigest() != guards_digest:
        return None
    table = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='generation_content_epoch'").fetchone()
    if not table:
        return None
    signatures = {name: digest for name, digest in guard_signatures.items()
                  if name.startswith("generation_content_")}
    encoded = json.dumps(signatures, sort_keys=True, separators=(',', ':')).encode()
    if hashlib.sha256(encoded).hexdigest() != expected:
        return None
    schema = connection.execute('PRAGMA schema_version').fetchone()[0]
    epoch = connection.execute('SELECT value FROM generation_content_epoch WHERE singleton=1').fetchone()
    store = connection.execute('SELECT store_id,schema_identity FROM projection_store_identity WHERE singleton=1').fetchone()
    return (store[0], store[1], schema, epoch[0]) if store and epoch else None


def generation_binding(row):
    values = {key: row[key] for key in row.keys() if key not in _VOLATILE}
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(',', ':'), default=bytes.hex).encode()).hexdigest()


def reply_proof(raw):
    """Bind the length and each seekable block, including counts and omissions."""
    if raw is None:
        return b""
    return len(raw).to_bytes(8, "big") + b"".join(
        hashlib.sha256(raw[i:i + REPLY_BLOCK]).digest() for i in range(0, len(raw), REPLY_BLOCK))


def stored_reply_proof(db, generation):
    if db.execute("PRAGMA user_version").fetchone()[0] < 49:
        return b""
    row = db.execute("""SELECT reply_index,window_totals IS NULL FROM analysis_publications
                        WHERE generation_id=?""", (generation,)).fetchone()
    if row and row[0] is not None and row[1]:
        raise ValueError("analysis_publication_results_invalid")
    return reply_proof(row[0]) if row else b""


@dataclass(frozen=True, slots=True)
class ValidationReceipt:
    generation_id: str
    stamp: tuple
    binding: str
    expires_at: float
    proof: object | None = None
    replies: bytes = b""


def capture_receipt(connection, generation_id, *, verified_stamp, monotonic=time.monotonic):
    """Called inside the transaction that independently checked the persisted records."""

    stamp = content_stamp(connection)
    if stamp is None or verified_stamp != stamp:
        return None
    row = connection.execute('SELECT * FROM projection_generations WHERE generation_id=?',
                             (generation_id,)).fetchone()
    if row is None or row['status'] != 'validated':
        return None
    return ValidationReceipt(generation_id, stamp, generation_binding(row),
                             monotonic() + RECEIPT_SECONDS, replies=stored_reply_proof(connection, generation_id))


class ValidationReceipts:
    def __init__(self, *, monotonic=time.monotonic):
        self.clock = monotonic
        self.entries = OrderedDict()
        self.lock = RLock()

    def put(self, receipt):
        if receipt is None:
            return
        with self.lock:
            # Keep the large graph proof only for the latest candidate.
            for key, pending in self.entries.items():
                if pending.proof is not None:
                    self.entries[key] = replace(pending, proof=None)
            self.entries[receipt.generation_id] = receipt
            self.entries.move_to_end(receipt.generation_id)
            while len(self.entries) > MAX_RECEIPTS:
                self.entries.popitem(last=False)

    def take(self, connection, generation):
        """Consume once while the activation transaction excludes competing writers."""

        if not connection.in_transaction:
            raise ValueError('validation_receipt_requires_transaction')
        with self.lock:
            receipt = self.entries.pop(generation['generation_id'], None)
        if (receipt is not None and self.clock() < receipt.expires_at
            and receipt.binding == generation_binding(generation)
            and receipt.stamp == content_stamp(connection)
            and receipt.replies == stored_reply_proof(connection, receipt.generation_id)):
            return receipt
        return None


def publication_receipt(db, stamp, binding, replies=b""):
    """Bind the verified selection to this file and catalog across a restart."""
    identity = db._secured_file_identity
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if not identity or not identity[1] or version not in (44, 45, 46, 47, 48, 49, 50, 51, 52, 53):
        return None
    data = json.dumps([version, identity, stamp, binding], separators=(',', ':')).encode()
    return stamp[-1].to_bytes(8, 'big') + hashlib.sha256(data + replies).digest() + replies


def matches_summary(db, generation, stamp):
    """The selected intervals cannot change in place under the version 47 guards.

    Private candidates and collection can advance the global epoch. The file,
    schema cookie, trigger catalog and witnessed generation must still match.
    Startup uses the stronger selection replay in matches_publication.
    """
    saved = generation["startup_receipt"]
    if not stamp or not isinstance(saved, bytes) or len(saved) < RECEIPT_HEADER:
        return False
    epoch = int.from_bytes(saved[:8], "big")
    binding = generation_binding(dict(generation, startup_receipt=None))
    return epoch <= stamp[-1] and saved == publication_receipt(db, (*stamp[:3], epoch), binding,
                                                               saved[RECEIPT_HEADER:])


def matches_publication(db, generation, stamp):
    saved = generation["startup_receipt"]
    if not matches_summary(db, generation, stamp):
        return False
    epoch = int.from_bytes(saved[:8], 'big')
    if saved[RECEIPT_HEADER:] != stored_reply_proof(db, generation["generation_id"]):
        return False
    if epoch == stamp[-1]:
        return True
    if db.execute('PRAGMA user_version').fetchone()[0] >= 46:
        from app.analytics.graph_analysis_versions import selection_digest
        return selection_digest(db, generation['generation_id'], generation['creator_account_id']) == generation['analysis_selection_digest']
    # Active selections and their referenced facts are immutable under the checked triggers.
    from app.analytics.graph_analysis_facts import selected_block_payload, selection_hasher

    selection = selection_hasher(generation["generation_id"], generation["creator_account_id"])
    rows = db.execute("""
        SELECT s.*, b.digest FROM generation_analysis_blocks AS s
        JOIN analysis_blocks AS b USING(block_id)
        WHERE s.generation_id=? ORDER BY s.conversation_ordinal,s.block_ordinal
    """, (generation["generation_id"],))
    for block in rows:
        selection.update(selected_block_payload(block))
    return selection.digest() == generation["analysis_selection_digest"]
