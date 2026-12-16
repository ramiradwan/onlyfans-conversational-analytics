"""Versioned normalization identity and limits for the optional literal index."""

import hashlib

from app.analytics.nlp_findings_store import encoded
from app.nlp.profiles import PolicyIdentity

MAX_BYTES = 32 * 1024 * 1024

_POLICY_BYTES = encoded({'schema': 'nlp-literal-policy.v2', 'unicode': 'NFC', 'strip': True,
                         'spelling_case': 'preserve', 'grouping_case': 'casefold', 'max_codepoints': 256, 'equivalence': False,
                         'literal_type_schema': 'nlp-literal-type.v1',
                         'type_inputs': ['task_contract','canonical_exact_taxonomy','category_id'],
                         'namespace': None})
POLICY = PolicyIdentity(policy_id='nlp.literal', revision='2', sha256=hashlib.sha256(_POLICY_BYTES).hexdigest())
