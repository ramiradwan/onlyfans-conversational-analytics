"""Read committed local analysis through its ordinary source and retention checks."""
from app.persistence.committed_results import ResultReader
from app.security.runtime_policy import AuthContext, IdentityAccountAuthority, RuntimePolicy


def saved_result_page(database, owner, after=""):
    with database.transaction(immediate=False) as db:
        rows = ResultReader(db).saved_page(owner, after)
        return {"items": [{"contribution_id": row["contribution_id"], "kind": row["kind"]} for row in rows[:50]],
                "next": rows[49]["contribution_id"] if len(rows) > 50 else None}



def saved_result_document(database, authentication, auth_db, owner, identifier, kind):
    from app.analytics.factory import create_contribution_reader

    # The existing readers require an immutable identity scope. It carries zero
    # execution references and exists only inside this verified read operation.
    policy = RuntimePolicy(
        AuthContext(owner.principal_id, owner.creator_account_id, "creator"),
        authentication._authorization_epoch(auth_db),
        identity_authority=IdentityAccountAuthority(owner.organization_id, owner.installation_id,
            owner.installation_key_id, owner.installation_key_jkt, (), ()),
    )
    reader = create_contribution_reader(database, clock=authentication._now)
    if kind == "Full":
        return reader.export_document(identifier, policy=policy)
    from app.persistence.text_analysis_authority import TextAnalysisAuthorityStore
    from app.persistence.text_analysis_preview import TextAnalysisPreviewStore

    preview = TextAnalysisPreviewStore(reader)
    with database.transaction() as db:
        output, _ = preview.read_shown_in(db, identifier, policy=policy)
        preview.validate_saved_reference_in(TextAnalysisAuthorityStore(authentication), auth_db, db, output)
        return preview.saved_view_in(db, output, policy=policy).model_dump(mode="json")
