"""居民为一份已出具凭据向登记在案的助办点授予限时、限类别的查验许可。

许可只覆盖一份已出具凭据、一个查验用途、居民选定的材料类别和一段有效期。
助办点经办人以自己的身份查验时，只得到其选定的、且经居民批准的类别和查验
结论，不含内部案件号、原材料摘要或未批准类别。查验结果按提交当时的状态
签名冻结，可交回该点复核，但不能用于持续读取现时状态。居民可在查验前撤回。
"""

from hashlib import sha256
import hmac
import json

from . import audit, certificates, identity, materials
from .contracts import (
    CATEGORIES, assist_staff, category, choose, fields, forbidden, identifier, integer, missing,
    stale,
)

DOMAIN = b"marketdesk/assist-check/v1\0"
MAX_HOURS = 72
PURPOSES = frozenset({"eligibility", "subsidy", "housing", "service"})
RESULT_FIELDS = (
    "assist", "certificate", "purpose", "categories", "conclusion", "status",
    "checked", "valid_until", "operator", "office",
)


def sign(key, document):
    return hmac.new(key, DOMAIN + certificates.canonical(document).encode(), sha256).hexdigest()


def read(db, code):
    row = db.execute("SELECT * FROM assists WHERE code=?", (identifier(code, "助办许可编号"),)).fetchone()
    if row is None:
        missing()
    return row


def approved(row):
    return json.loads(row["categories"])


def view(row, now):
    state = row["state"]
    if state == "open" and now >= row["expires"]:
        state = "expired"
    return {
        "assist": row["code"], "certificate": row["certificate"], "office": row["office"],
        "purpose": row["purpose"], "categories": approved(row), "expires": row["expires"],
        "state": state, "reason": row["close_reason"],
    }


def record(db, code):
    row = db.execute("SELECT * FROM certificates WHERE code=?", (identifier(code, "凭据编号"),)).fetchone()
    if row is None:
        missing()
    return row


def own(who, row):
    return who.role == "resident" and who.code == row["owner"]


def point(who, row):
    return assist_staff(who.role) and who.office == row["office"]


def resolve_purpose(row, value):
    purpose = choose(value, PURPOSES, "查验用途")
    if purpose != row["purpose"]:
        stale("assist_purpose", "本次查验用途与居民授予的用途不符")
    return purpose


def selections(value):
    if not isinstance(value, list) or not 1 <= len(value) <= len(CATEGORIES):
        stale("assist_categories", "请选择一项或多项材料类别")
    result = []
    for item in value:
        kind = category(item)
        if kind in result:
            stale("assist_categories", "材料类别不可重复")
        result.append(kind)
    return result


def grant(db, who, now, data):
    fields(data, ("case", "certificate", "assist", "office", "purpose", "categories", "expires"))
    if who.role != "resident":
        forbidden()
    identity.require_fresh(db, who, now)
    row = materials.case(db, data["case"])
    if who.code != row["owner"]:
        missing()
    certificate = record(db, data["certificate"])
    if certificate["case_id"] != row["code"] or certificate["owner"] != who.code:
        missing()
    identity.office(db, row["office"])
    if certificates.state(db, certificate) != "current":
        stale("certificate_not_current", "当前证明已不再可出具")
    code = identifier(data["assist"], "助办许可编号")
    org = identity.office(db, identifier(data["office"], "助办点"))
    if org["area"] != identity.office(db, row["office"])["area"]:
        forbidden()
    purpose = choose(data["purpose"], PURPOSES, "查验用途")
    selected = selections(data["categories"])
    covered = {check["category"] for check in json.loads(certificate["payload"])["checks"]}
    if not set(selected) <= covered:
        stale("assist_categories", "所选类别不在该凭据已核验的范围内")
    end = integer(data["expires"], "许可截止", low=now + 1, high=now + MAX_HOURS * 3600)
    older = db.execute(
        "SELECT * FROM assists WHERE certificate=? AND office=? AND state='open'",
        (certificate["code"], org["code"]),
    ).fetchone()
    if older:
        if older["expires"] > now:
            stale("assist_open", "该助办点已持有此凭据的待用许可")
        db.execute(
            "UPDATE assists SET state='withdrawn',withdrawn=?,close_reason='expired' WHERE code=?",
            (now, older["code"]),
        )
        audit.log(db, now, "system", "assist_ended", older["code"], cid=row["code"],
                  offices=(older["office"],), detail={"reason": "expired"})
    if db.execute("SELECT 1 FROM assists WHERE code=?", (code,)).fetchone():
        stale("assist_exists", "助办许可编号已使用")
    db.execute(
        """INSERT INTO assists(code,owner,case_id,certificate,office,purpose,categories,issued,expires,state)
           VALUES(?,?,?,?,?,?,?,?,?,'open')""",
        (code, who.code, row["code"], certificate["code"], org["code"], purpose,
         certificates.canonical(sorted(selected)), now, end),
    )
    audit.log(db, now, who.code, "assist_granted", code, cid=row["code"],
              offices=(row["office"], org["code"]),
              detail={"purpose": purpose, "categories": sorted(selected)})
    return view(read(db, code), now) | {"case": row["code"]}


def revoke(db, who, now, data):
    fields(data, ("assist",))
    row = read(db, data["assist"])
    if not own(who, row):
        missing()
    identity.require_fresh(db, who, now)
    if row["state"] == "used":
        stale("assist_checked", "该许可已经查验，不能按当次结果撤回")
    if row["state"] == "withdrawn":
        return view(row, now)
    db.execute(
        "UPDATE assists SET state='withdrawn',withdrawn=?,close_reason='resident_withdrew' WHERE code=?",
        (now, row["code"]),
    )
    audit.log(db, now, who.code, "assist_withdrawn", row["code"], cid=row["case_id"],
              offices=(row["office"],),
              detail={"purpose": row["purpose"], "categories": approved(row)})
    return view(read(db, row["code"]), now)


def withdraw_matching(db, now, where, arguments, reason):
    rows = db.execute(
        f"""SELECT * FROM assists WHERE state='open' AND ({where}) ORDER BY code""",
        arguments,
    ).fetchall()
    for row in rows:
        db.execute(
            "UPDATE assists SET state='withdrawn',withdrawn=?,close_reason=? WHERE code=?",
            (now, reason, row["code"]),
        )
        audit.log(db, now, "system", "assist_ended", row["code"], cid=row["case_id"],
                  offices=(row["office"],),
                  detail={"reason": reason, "purpose": row["purpose"], "categories": approved(row)})
    return [row["code"] for row in rows]


def stored(db, row):
    return db.execute("SELECT * FROM assist_checks WHERE assist=?", (row["code"],)).fetchone()


def query(db, who, now, data):
    fields(data, ("assist",), ("purpose",))
    row = read(db, data["assist"])
    mine = own(who, row)
    if not mine:
        if not point(who, row):
            missing()
        if "purpose" not in data:
            stale("assist_purpose", "查验须说明居民授予的用途")
        resolve_purpose(row, data["purpose"])
    result = view(row, now) | {"checked": None}
    if mine:
        result["case"] = row["case_id"]
    checked = stored(db, row)
    if checked:
        result["checked"] = checked["checked"]
        if not mine:
            result["result"] = json.loads(checked["payload"])
    return result


def listing(db, who, now, data):
    fields(data, optional=("after", "limit"))
    after = identifier(data["after"], "游标") if "after" in data else ""
    limit = integer(data.get("limit", 30), "页长", low=1, high=100)
    if who.role == "resident":
        column, key = "owner", who.code
    elif assist_staff(who.role) and who.office:
        column, key = "office", who.office
    else:
        forbidden()
    rows = db.execute(
        f"""SELECT * FROM assists WHERE {column}=? AND code>? ORDER BY code LIMIT ?""",
        (key, after, limit + 1),
    ).fetchall()
    items = []
    for row in rows[:limit]:
        entry = view(row, now)
        if who.role == "resident":
            entry["case"] = row["case_id"]
        items.append(entry)
    return {"items": items, "next_after": items[-1]["assist"] if len(rows) > limit else None}


def live(db, who, now, row):
    if not point(who, row):
        missing()
    if row["state"] == "withdrawn":
        stale("assist_unavailable", "助办许可已撤回")
    if row["state"] == "open" and not row["issued"] <= now < row["expires"]:
        stale("assist_expired", "助办许可已过期")
    identity.office(db, row["office"])
    parent = materials.case(db, row["case_id"])
    identity.office(db, parent["office"])
    if not identity.available(identity.lookup(db, parent["owner"])):
        stale("resident_unavailable", "该居民账号当前无法授权")
    return parent


def frozen(previous, key):
    body = json.loads(previous["payload"])
    if not hmac.compare_digest(sign(key, body), previous["signature"]):
        raise RuntimeError("助办查验记录签名不一致")
    return {"result": {field: body[field] for field in RESULT_FIELDS},
            "signature": previous["signature"]}


def perform(db, who, now, data, key):
    fields(data, ("assist", "purpose"), ("categories",))
    row = read(db, data["assist"])
    if not point(who, row):
        missing()
    identity.require_fresh(db, who, now)
    resolve_purpose(row, data["purpose"])
    requested = selections(data.get("categories", approved(row)))
    if not set(requested) <= set(approved(row)):
        forbidden()
    previous = stored(db, row)
    if previous:
        if sorted(requested) != sorted(json.loads(previous["categories"])):
            stale("assist_scope_changed", "再次核验须保持原查验类别")
        return frozen(previous, key)
    live(db, who, now, row)
    if row["state"] != "open":
        stale("assist_unavailable", "助办许可已结束")
    certificate = record(db, row["certificate"])
    if certificate["owner"] != row["owner"] or certificate["case_id"] != row["case_id"]:
        missing()
    if certificates.state(db, certificate) != "current":
        stale("certificate_not_current", "当前证明已不再可出具")
    parent = materials.case(db, row["case_id"])
    snapshot = {check["category"]: check["revision"]
                for check in json.loads(certificate["payload"])["checks"]}
    selected = requested
    if not set(selected) <= set(snapshot):
        stale("assist_categories", "所选类别不在该凭据已核验的范围内")
    for kind in selected:
        current = materials.current(db, parent["code"], kind)
        if current is None or current["revision"] != snapshot[kind]:
            stale("certificate_not_current", "当前证明已不再可出具")
    outcome = {
        "assist": row["code"], "certificate": certificate["code"], "purpose": row["purpose"],
        "categories": sorted(selected), "conclusion": "verified", "status": "current",
        "checked": now, "valid_until": row["expires"],
        "operator": who.code, "office": who.office,
    }
    mark = sign(key, outcome)
    db.execute(
        "UPDATE assists SET state='used',withdrawn=?,close_reason='checked' WHERE code=?",
        (now, row["code"]),
    )
    db.execute(
        """INSERT INTO assist_checks(assist,certificate,office,operator,purpose,categories,verdict,
                                     checked,payload,signature) VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (row["code"], certificate["code"], who.office, who.code, row["purpose"],
         certificates.canonical(sorted(selected)), outcome["conclusion"], now,
         certificates.canonical(outcome), mark),
    )
    audit.log(db, now, who.code, "assist_checked", row["code"], cid=row["case_id"],
              offices=(who.office, parent["office"]),
              detail={"purpose": row["purpose"], "categories": sorted(selected),
                      "conclusion": outcome["conclusion"]})
    return {"result": outcome, "signature": mark}


def verify(db, who, now, data, key):
    """按查验当时冻结的状态和披露内容复核，不读取现时许可或凭据状态。"""
    fields(data, ("assist", "purpose", "result", "signature"))
    row = read(db, data["assist"])
    if not point(who, row):
        missing()
    resolve_purpose(row, data["purpose"])
    outcome = data["result"]
    if not isinstance(outcome, dict) or not isinstance(data["signature"], str):
        stale("assist_result", "查验结果须为对象")
    previous = stored(db, row)
    if previous is None:
        missing()
    if outcome.get("assist") != row["code"] or outcome.get("purpose") != row["purpose"]:
        return {"valid": False, "reason": "result"}
    if not hmac.compare_digest(data["signature"], previous["signature"]):
        return {"valid": False, "reason": "signature"}
    if not hmac.compare_digest(sign(key, json.loads(previous["payload"])), previous["signature"]):
        return {"valid": False, "reason": "signature"}
    if certificates.canonical(outcome) != previous["payload"]:
        return {"valid": False, "reason": "result"}
    body = json.loads(previous["payload"])
    return {"valid": True, "assist": row["code"], "certificate": previous["certificate"],
            "conclusion": body["conclusion"], "status": body["status"],
            "purpose": body["purpose"], "categories": body["categories"],
            "checked": body["checked"], "valid_until": body["valid_until"],
            "operator": previous["operator"], "office": previous["office"]}
