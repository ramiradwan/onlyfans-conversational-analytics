"""Bounded canonical identity checks for saved questions."""

from app.analytics.errors import CanonicalRevisionChanged
from app.analytics.source_tokens import SourceTokens


def canonical_question_identity(db, account, revision, budget):
    budget.check()
    token = SourceTokens().token(db, account)
    budget.consume(2)
    if token is None or token.revision != revision:
        raise CanonicalRevisionChanged()
    return token.identity
