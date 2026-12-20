# History kind adoption

<!-- CODE-VERIFY: extension/qualification/signer-release.mjs SIGNER_RELEASE, extension/transport/read-only-history-coordinator.mts -->

The product pins connector `0.6.0-rc.6`. The Agent uses observe-only capture and
one independently verified parameter source per worker. Its publication
authority is separate from account proof and the versioned history-kind mapping.

The reviewed prerelease delivers versioned client categories in an optional
page dictionary. The Agent validates the account, conversation, read generation,
row positions, source IDs and category indices before reconstructing `event_kind`.
It is a bounded client parity standard. It supplies no backend guarantee
and enables no pricing capability. The Agent preserves every record and commits
the metadata with the record through its existing page transaction and outbox.

Brain stores the category with the account and conversation binding. Category
changes participate in canonical hashes, merges, source identities and answer
invalidation. Passive observations without metadata preserve an existing kind.
Immutable record content, deletion barriers and account isolation still apply.

## Explicit reply observations

Full capture uses the pure `/observations` entry. A complete matching GET page
can establish `passive-history`. Socket records and partial reads use
`passive-message`. An inferred own echo without a verified sender remains
sparse. The page cannot claim an authenticated read or supply a client category.
The hook envelope uses version `3` and its control channel uses version `2`.
Neither changes the WebSocket protocol. Authenticated message pages request
`connector-history/v1` with the inventory peer when known. A missing optional
projection requires no repeat read.

The optional `message.observation` object has exactly these fields.

| Field | Accepted value |
| --- | --- |
| `v` | Integer 1 |
| `sources` | Sorted unique list of one to three sources. Each delta has one source, either `authenticated-history` from the signer or a passive source. |
| `basis` | `explicit`, `flag`, `participant`, `page` or `unknown` |
| `media_count` | An integer from 0 to 2,147,483,647 or a field state |
| `is_from_queue` | A boolean or a field state |
| `changed_at` | A UTC timestamp with milliseconds or a field state |
| `reply` | A pair `["ref", targetId]` or a single state in an array. A target uses ASCII letters, digits, hyphens and underscores, up to 200 characters. Self-links are rejected. |

Conflicts persist. A known value survives a sparse reread. Two different known
values yield a conflict. The remaining states, in descending precedence, are
`unsupported`, `null-id`, `no-id`, `null`, `absent` and `unavailable`. Only
replies use the two ID states. Sources are combined and the strongest direction
basis in the table wins. A queue flag cannot establish authorship and a change
time alone cannot establish an edit. No quoted body or attachment is retained
in the observation. The source and target remain separate records.

Requesting `include_reply` on saved evidence context allows one optional
`reply_to` for the cited message. It is a zero-based index into `items` or a
separate, independently verified item from the same report when outside the
window. The usual byte, retention and work limits apply. Missing or disputed
targets offer no navigation. A link establishes only the platform reference.
Message order and substantive response attribution remain separate.

The import must reach `history_start`. Catch-up must reach its granted time
boundary or the start of history. An overlapping page cannot close either job.
The coordinator therefore keeps the ordinary page reader for those jobs.

## Category consumers

Both canonical question adapters require the per-record schema
`connector-history-kind/v1`, mapping `onlyfans-event-kind/0.2.0` and evidence
standard `client-parity`. Supported human categories become messages, including
media-only records. Supported non-message categories become systems. Missing,
unfamiliar and unsupported metadata remains unknown. The legacy observation
sidecar keeps its unknown interpretation and cannot substitute for this field.

Text findings exclude supported system events before selecting the latest 32
preview messages and when checking saved evidence. Records of unknown kind
remain eligible for text analysis. Source retrieval and surrounding stored
entries in `analytics-evidence-context.v2` retain platform notices.

The conversation graph omits supported system events before deriving message
nodes, speaker relations, literal entities and message order. The same selection
feeds conversation and account activity, reply metrics and topic counts.
The inbox unread count comes from chat metadata. Records of unknown kind retain
their previous treatment. The canonical archive retains all imported record
kinds under its existing retention and erasure rules.

The bounded reply selector excludes systems before choosing the latest message.
Unknowns remain ordering contenders. Later and tied unknowns block a positive
no-reply result. Tied known messages without authoritative order also block it.
An empty classified set provides no no-reply evidence. Cutoff, retention, coverage,
work budgets and publication checks continue to constrain each answer.

## Question version proposal

Propose `no_later_creator_reply.client_parity.v1` for latest retained client-category
message semantics. Keep it separate from the approved latest imported inbox entry
question. Its definition digest should bind the per-record schema, mapping,
evidence standard and supported pin set alongside the existing time and coverage
rules. Queue and mass-message reply decisions remain outside this proposal.

Activating and claiming acceptance for that question requires an owner-approved
acceptance-manifest change. This adoption leaves the manifest and public question
identifier unchanged. The implementation definition revision advances to
`canonical.client-parity.v1` so old cursors and answer definitions cannot carry
over to the changed semantics. These regression tests establish consumer behavior and
do not establish analytics qualification. No qualification job is requested.
