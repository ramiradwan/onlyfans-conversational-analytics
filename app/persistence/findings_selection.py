"""Canonical saved-view decisions. Callers hold the account's write transaction."""


def select_in(db, installation, account, profile, *, enrollment=None, intent=None, binding=None):
    # The account clock survives deletion of a selection and advances for
    # every change. The row version also covers restored removal decisions.
    db.execute(
        "INSERT INTO findings_selections(installation_id,creator_account_id,selection_version,"
        "state,profile_sha256,enrollment_id,recovery_intent,selection_binding) "
        "VALUES(?1,?2,1+max("
        "coalesce((SELECT change_revision FROM analytics_change_heads WHERE creator_account_id=?2),0),"
        "coalesce((SELECT max(selection_version) FROM findings_selections WHERE creator_account_id=?2),0)"
        "),'selected',?3,?4,?5,?6) "
        "ON CONFLICT(installation_id,creator_account_id) DO UPDATE SET "
        "selection_version=excluded.selection_version,state='selected',"
        "profile_sha256=excluded.profile_sha256,enrollment_id=excluded.enrollment_id,"
        "recovery_intent=excluded.recovery_intent,selection_binding=excluded.selection_binding",
        (installation, account, profile, enrollment, intent, binding),
    )


def remove_in(db, account):
    # Keep the last recovery intent so a retry cannot reselect a removed view.
    db.execute(
        "UPDATE findings_selections SET state='removed',selection_version=selection_version+1, "
        "profile_sha256=NULL,enrollment_id=NULL,selection_binding=NULL "
        "WHERE creator_account_id=? AND state='selected'", (account,),
    )
