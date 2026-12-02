"""面向一次试用用途的申请、资源复核和独立安全批准。"""

from ..values import choice, digest, flag, human, ident, integer, json_bytes, json_value, object_value, refuse
from . import calendar, directory, limits, specs

REREVIEW_ACTIONS = frozenset({"rereview-grant", "re-review-grant", "recheck-grant",
                              "request-rereview", "hold-grant"})


def request(db, code):
    row = db.execute(
        """SELECT r.*,s.bench,s.revision AS current_revision,s.canceled AS window_canceled,
                  b.org AS bench_org,b.active AS bench_active,b.adapter,b.parallel,o.active AS bench_org_active,
                  p.org AS requester_org,p.fingerprint,p.active AS peer_active,u.active AS peer_org_active
           FROM requests r JOIN slots s ON s.code=r.slot JOIN benches b ON b.code=s.bench
           JOIN orgs o ON o.code=b.org JOIN peers p ON p.code=r.peer JOIN orgs u ON u.code=p.org
           WHERE r.code=?""", (ident(code, "申请"),),
    ).fetchone()
    if row is None:
        refuse("unknown", "没有可办理的联调申请")
    return row


def submit(db, peer, now, raw, journal):
    directory.role(peer, "partner")
    object_value(raw, ("grant", "window", "operation", "starts", "ends", "quota", "purpose"),
                 ("limits", "spec", "spec_code", "parameter_spec", "family",
                  "spec_revision", "revision", "spec_version", "version"))
    code = ident(raw["grant"], "申请")
    slot = calendar.window(db, raw["window"])
    if slot["canceled"] is not None or not slot["bench_active"] or not slot["org_active"] or slot["ends"] <= now:
        refuse("closed", "该开放窗已不能接收申请")
    if slot["org"] == peer.org:
        refuse("same_org", "该办理面向跨机构联调")
    starts = integer(raw["starts"], "申请开始", max(now, slot["starts"]), slot["ends"] - 1)
    ends = integer(raw["ends"], "申请截止", starts + 1, slot["ends"])
    operation = choice(raw["operation"], json_value(slot["operations"]), "操作")
    quota, purpose = integer(raw["quota"], "额度", 1, slot["quota"]), human(raw["purpose"], "申请用途")
    window_limits = json_value(slot["limits"])
    spec_row, spec_conv = specs.selection_for_request(db, operation, raw)
    spec_code = spec_row["code"] if spec_row is not None else None
    spec_revision = spec_row["revision"] if spec_row is not None else None
    chosen = specs.resolve_grant_limits(spec_conv, operation, window_limits[operation],
                                       raw.get("limits", {}))
    spec_binding = specs.fact(spec_code, spec_revision)
    count = db.execute(
        """INSERT OR IGNORE INTO requests(code,peer,slot,slot_revision,operation,starts,ends,quota,purpose,limits,submitted,state,
                                          spec_code,spec_revision)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,'pending',?,?)""",
        (code, peer.code, slot["code"], slot["revision"], operation, starts, ends, quota, purpose,
         json_bytes(chosen), now, spec_code, spec_revision),
    ).rowcount
    if not count:
        refuse("exists", "申请标识已使用")
    facts = {"peer": peer.code, "window": slot["code"], "operation": operation, "starts": starts,
             "ends": ends, "quota": quota, "slot_revision": slot["revision"],
             "limits": chosen, "purpose_hash": digest(purpose), "spec": spec_binding}
    journal.record(db, now, peer.code, "grant-requested", code, facts)
    return {"grant": code, "state": "pending"} | {k:v for k,v in facts.items() if k != "purpose_hash"}


def viewer(peer, row):
    if peer.code == row["peer"] or (peer.role == "steward" and peer.org == row["bench_org"]):
        return
    if peer.role == "safety" and peer.org not in {row["bench_org"], row["requester_org"]}:
        return
    refuse("unknown", "没有可办理的联调申请")


def review_role(peer, row):
    directory.role(peer, "steward", "safety")
    viewer(peer, row)
    return peer.role


def base_issue(row, now):
    if row["state"] != "approved" or row["stopped"] is not None:
        return "grant_closed"
    if row["spec_rereview"] is not None:
        return "rereview_required"
    if not row["peer_active"] or not row["peer_org_active"]:
        return "peer_closed"
    if not row["bench_active"] or not row["bench_org_active"]:
        return "bench_closed"
    if row["window_canceled"] is not None or row["slot_revision"] != row["current_revision"]:
        return "window_closed"
    if not row["starts"] <= now < row["ends"]:
        return "grant_time"
    return None


def authorize(row, now):
    reason = base_issue(row, now)
    if reason:
        refuse(reason, "申请在当前时刻不允许联调")


def review(db, peer, now, raw, journal):
    object_value(raw, ("grant", "approved", "note"))
    row = request(db, raw["grant"])
    kind = review_role(peer, row)
    if (row["state"] != "pending" or row["stopped"] is not None or row["ends"] <= now or
            row["window_canceled"] is not None or not row["bench_active"] or not row["bench_org_active"]
            or not row["peer_active"] or not row["peer_org_active"]):
        refuse("review_state", "该申请已不能继续批准")
    approved, note = flag(raw["approved"]), human(raw["note"])
    count = db.execute("INSERT OR IGNORE INTO reviews VALUES(?,?,?,?,?,?)",
                       (row["code"], kind, peer.code, int(approved), note, now)).rowcount
    if not count:
        refuse("review_once", "该职责对本申请已有不可变裁定")
    votes = db.execute("SELECT count(*) FROM reviews WHERE request=? AND approved=1", (row["code"],)).fetchone()[0]
    state = "denied" if not approved else ("approved" if votes == 2 else "pending")
    if state != "pending":
        db.execute("UPDATE requests SET state=?,decided=? WHERE code=?", (state, now, row["code"]))
    journal.record(db, now, peer.code, "grant-reviewed", row["code"], {"kind": kind, "approved": approved, "state": state, "note_hash": digest(note)})
    return {"grant": row["code"], "state": state, "approved_roles": votes}


def stop(db, peer, now, raw, journal):
    object_value(raw, ("grant", "reason"))
    row = request(db, raw["grant"])
    viewer(peer, row)
    reason = human(raw["reason"])
    if row["stopped"] is not None:
        return {"grant": row["code"], "changed": False}
    db.execute("UPDATE requests SET stopped=? WHERE code=?", (now, row["code"]))
    journal.record(db, now, peer.code, "grant-stopped", row["code"], {"reason": reason})
    return {"grant": row["code"], "changed": True}


def _rereview_record(row):
    return {"at": row["spec_rereview"], "by": row["spec_rereview_by"], "reason": row["spec_rereview_reason"]}


def _mark_rereview(db, now, row, actor, role, reason, journal):
    if row["spec_rereview"] is not None:
        return {"grant": row["code"], "changed": False, "block": "rereview_required",
                "rereview": _rereview_record(row)}
    db.execute("UPDATE requests SET spec_rereview=?,spec_rereview_by=?,spec_rereview_reason=? WHERE code=?",
               (now, actor, reason, row["code"]))
    journal.record(db, now, actor, "grant-rereview", row["code"],
                    {"reason": reason, "by": actor, "role": role,
                     "spec": specs.fact(row["spec_code"], row["spec_revision"])})
    return {"grant": row["code"], "changed": True, "block": "rereview_required",
            "rereview": {"at": now, "by": actor, "reason": reason}}


def rereview(db, peer, now, raw, journal):
    """值班复核方明确要求某授权按新版参数规范重新复核。

    标记后该授权不再按旧口径进门：新占位、凭据校验和在途提交都会被拦截，
    调度回收会把尚未终态的工作置为 stopped(rereview_required)。
    """
    object_value(raw, ("grant", "reason"))
    row = request(db, raw["grant"])
    kind = review_role(peer, row)
    reason = human(raw["reason"], "复核说明")
    return _mark_rereview(db, now, row, peer.code, kind, reason, journal)


def rereview_local(db, now, raw, journal):
    object_value(raw, ("grant", "reason"))
    row = request(db, raw["grant"])
    reason = human(raw["reason"], "复核说明")
    return _mark_rereview(db, now, row, "operator", "operator", reason, journal)


def view(db, peer, now, raw, journal):
    object_value(raw, ("grant",))
    row = request(db, raw["grant"])
    viewer(peer, row)
    keys = ("code", "peer", "slot", "operation", "starts", "ends", "quota", "purpose", "state", "decided", "stopped")
    votes = db.execute("SELECT kind,approved,note,at FROM reviews WHERE request=? ORDER BY kind", (row["code"],)).fetchall()
    charge, = db.execute("SELECT count(*) FROM jobs WHERE grant_code=?", (row["code"],)).fetchone()
    spec_view = specs.view(db, row["spec_code"], row["spec_revision"]) if row["spec_code"] is not None else None
    return {key: row[key] for key in keys} | {
        "block": base_issue(row, now), "limits": json_value(row["limits"]),
        "reviews": [dict(vote) for vote in votes], "recorded_calls": charge,
        "spec": spec_view,
        "rereview": _rereview_record(row) if row["spec_rereview"] is not None else None,
    }
