"""Versioned normalization identity and limits for the optional literal index."""

import hashlib

from app.analytics.nlp_findings_store import encoded
from app.nlp.profiles import PolicyIdentity

MAX_BYTES = 32 * 1024 * 1024
MAX_OCCURRENCES = 100_000
MAX_RECORDS = 100_000

_POLICY_BYTES = encoded({'schema': 'nlp-literal-policy.v1', 'unicode': 'NFC', 'strip': True,
                         'case': 'preserve', 'max_codepoints': 256, 'equivalence': False,
                         'literal_type_schema': 'nlp-literal-type.v1',
                         'type_inputs': ['task_contract','canonical_exact_taxonomy','category_id'],
                         'namespace': 'random_per_account_enrollment_removed_on_account_erasure'})
POLICY = PolicyIdentity(policy_id='nlp.literal', revision='1', sha256=hashlib.sha256(_POLICY_BYTES).hexdigest())
