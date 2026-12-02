"""独立复核参数规范登记、版本钉扎和重新复核标记的权威证据。"""

from ..values import json_value
from .authorities import exactly, issue


def registry(db, events):
    rows = db.execute("SELECT * FROM param_specs ORDER BY code,revision").fetchall()
    currents = {}
    indexed = set()
    for row in rows:
        label = f"{row['code']}#{row['revision']}"
        indexed.add(label)
        try:
            convention = json_value(row["convention"])
        except (ValueError, TypeError):
            yield issue("spec", label, "convention")
            continue
        if (convention.get("code"), convention.get("revision"), convention.get("operation")) != (
                row["code"], row["revision"], row["operation"]):
            yield issue("spec", label, "convention")
        if row["status"] not in {"enabled", "retired"} or row["current"] not in (0, 1):
            yield issue("spec", label, "status")
        if row["current"]:
            currents.setdefault(row["code"], []).append(row["revision"])
        if row["actor"] != "system":
            registered = exactly(events.get(label, {}), "spec-registered")
            expected_facts = {"code": row["code"], "revision": row["revision"],
                              "operation": row["operation"], "convention": convention}
            if row["note"] is not None:
                expected_facts["reason"] = row["note"]
            if (not registered or registered["actor"] != row["actor"]
                    or registered["at"] != row["registered"] or registered["facts"] != expected_facts):
                yield issue("spec", label, "registration")
    for code, revisions in currents.items():
        if len(revisions) != 1:
            yield issue("spec", code, "current")

    for subject, kinds in events.items():
        for item in kinds.get("spec-registered", ()):
            code, sep, revision_text = subject.rpartition("#")
            if not sep or not revision_text.isdigit():
                yield issue("spec", subject, "subject")
                continue
            if not db.execute("SELECT 1 FROM param_specs WHERE code=? AND revision=?",
                              (code, int(revision_text))).fetchone():
                yield issue("spec", subject, "missing_record")

    for grant in db.execute("SELECT code,spec_code,spec_revision FROM requests"):
        if grant["spec_code"] is not None and not db.execute(
                "SELECT 1 FROM param_specs WHERE code=? AND revision=?",
                (grant["spec_code"], grant["spec_revision"])).fetchone():
            yield issue("grant", grant["code"], "spec_pin")

    for row in db.execute("""SELECT r.code,r.spec_rereview,r.spec_rereview_by,r.spec_rereview_reason,
                                    e.at AS event_at,e.actor AS event_actor,e.facts AS event_facts
                             FROM requests r LEFT JOIN journal e
                               ON e.subject=r.code AND e.kind='grant-rereview'"""):
        held = row["spec_rereview"] is not None
        event = ({"at": row["event_at"], "actor": row["event_actor"],
                  "facts": json_value(row["event_facts"])} if row["event_at"] is not None else None)
        if held:
            if (event is None or event["at"] != row["spec_rereview"]
                    or event["actor"] != row["spec_rereview_by"]
                    or event["facts"].get("reason") != row["spec_rereview_reason"]):
                yield issue("grant", row["code"], "rereview")
        elif event is not None:
            yield issue("grant", row["code"], "rereview_extra")


def checks(db, events):
    yield from registry(db, events)
