"""Bounded envelope-only rotation across retained stores. No plaintext is opened."""
from context_compiler import _core

STORES = ("content", "artifact", "experiment", "rule", "assurance")
UNSUPPORTED_STORES = ("prompt_versions", "prompt_score_quotes", "readiness_questions", "eval_text")


def _batch(conn, ring, org, row, target, stage, after, limit):
    from context_compiler.key_management import ORG_DEFAULT
    if stage == "rule":
        if org != ORG_DEFAULT:
            return [], False
        table, key, workspace, context = "cc_rule_versions", "t.digest", "'ws_default'", "'rule_revision/'||t.digest"
        where = ""
    elif stage == "assurance":
        table, key, workspace = "cc_assurance_records", "t.workspace_id||'/'||t.record_id::text", "t.workspace_id"
        context = "'assurance/'||t.kind||'/'||t.record_id::text"
        where = " AND (t.expires_at IS NULL OR t.expires_at>NOW())"
    else:
        table, ident = ("cc_workflow_artifacts", "version_id") if stage == "artifact" else ("cc_workflow_experiments", "experiment_id")
        key = f"t.workspace_id||'/'||t.{ident}::text"
        workspace = "t.workspace_id"
        context = "'workflow/'||t.workflow_id::text||'/'||t.version_id::text" if stage == "artifact" else "'experiment/'||t.experiment_id::text"
        where = " AND t.expires_at>NOW()"
    if conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is None:
        return [], False
    owner = "'org_default'" if stage == "rule" else "COALESCE(w.org_id,%s)"
    params = (org,after,limit+1) if stage == "rule" else (ORG_DEFAULT,org,after,limit+1)
    rows = conn.execute(f"""SELECT {key} AS key,t.ciphertext,{workspace} AS workspace,{context} AS context
        FROM {table} t LEFT JOIN cc_workspaces w ON w.workspace_id={workspace}
        WHERE {owner}=%s AND {key}>%s AND t.ciphertext LIKE 'ccenc2:%%'{where}
        ORDER BY {key} LIMIT %s FOR UPDATE OF t NOWAIT""", params).fetchall()
    return rows[:limit], len(rows)>limit


def rewrap(conn, ring, org, row, target, limit, after):
    from context_compiler import key_management as km
    original_cursor = after
    stage, cursor = "content", after
    if after.startswith("v") and ":" in after:
        version, after = after.split(":",1)
        if version != "v"+str(row["key_version"]):
            raise km.KeyConfigError("rotation_revision_conflict_restart", "The key changed; restart the rotation scan.",409)
        if ":" not in after:
            raise km.KeyConfigError("bad_rotation_cursor", "Invalid rotation cursor.")
        stage, cursor = after.split(":",1)
        if stage not in STORES:
            raise km.KeyConfigError("bad_rotation_cursor", "Invalid rotation cursor.")
    elif after:
        import uuid
        try: uuid.UUID(after)
        except ValueError:
            raise km.KeyConfigError("bad_rotation_cursor", "Invalid rotation cursor.") from None
    def checkpoint(store, position):
        return "v"+str(row["key_version"])+":"+store+":"+position
    result = {"rewrapped":0,"failed":0,"skipped":0,"scanned":0,"last":original_cursor,"more":False,
              "coverage":list(STORES), "coverage_complete":False,
              "unverified_stores":list(UNSUPPORTED_STORES), "safe_to_retire_old_key":False}
    for current in STORES[STORES.index(stage):]:
        position = cursor if current == stage else ""
        remaining = limit-result["scanned"]
        if remaining<=0:
            result["more"] = True
            return result
        if current=="content":
            batch = km._rewrap_rows(conn,ring,org,row,target,remaining,position)
            for name in ("rewrapped","failed","skipped","scanned"):
                result[name] += batch[name]
            if batch["last"]:
                result["last"] = checkpoint("content",batch["last"])
            if batch["more"]:
                result["more"] = True
                return result
            continue
        rows, more = _batch(conn,ring,org,row,target,current,position,remaining)
        for identifier, token, workspace, context in rows:
            result["last"] = checkpoint(current,identifier)
            result["scanned"] += 1
            try:
                kid = _core.envelope_key_id(token)
                source = ring.source_for(org,"local" if kid=="local" else row["provider"],kid,row.get("config"))
                replacement = target.rewrap(token,org,workspace,context,source)
                # Match the old token; concurrent deletion/change cannot resurrect or overwrite data.
                table = {"artifact":"cc_workflow_artifacts","experiment":"cc_workflow_experiments","rule":"cc_rule_versions","assurance":"cc_assurance_records"}[current]
                key = "digest" if current=="rule" else "workspace_id||'/'||"+{"artifact":"version_id","experiment":"experiment_id","assurance":"record_id"}[current]+"::text"
                updated = conn.execute(f"UPDATE {table} SET ciphertext=%s WHERE {key}=%s AND ciphertext=%s",(replacement,identifier,token)).rowcount
                result["rewrapped" if updated else "failed"] += 1
            except ValueError:
                result["failed"] += 1
        if more:
            result["more"] = True
            return result
    return result
