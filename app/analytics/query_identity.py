"""Bounded canonical identity checks for saved questions."""

from app.analytics.errors import CanonicalRevisionChanged
from app.analytics.source_snapshot import scan_identity
from app.analytics.source_tokens import SourceTokens


def canonical_question_identity(db, account, revision, budget):
    budget.check()
    token = SourceTokens().token(db, account)
    if token is not None:
        budget.consume(2)
        if token.revision != revision:
            raise CanonicalRevisionChanged()
        return token.identity
    identity, _, _ = scan_identity(db, account, revision,
        check=budget.check, consume=budget.consume, max_text=65_536)
    return identity
