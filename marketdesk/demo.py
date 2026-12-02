"""通过回环入口演示认领、分类核验、补正和签章。"""

from hashlib import sha256
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Thread
import time

from .contracts import Refusal
from .httpd import Server
from .service import Desk
from .store import Store
from .terminal import Client


def fixture():
    offices = [
        ("demo-stall", "合成接访点", "demo-area"),
        ("demo-registry", "合成户籍核验点", "demo-area"),
        ("demo-drawing", "合成图纸核验点", "demo-area"),
        ("demo-safety", "合成结构核验点", "demo-area"),
        ("demo-survey", "合成地点核验点", "demo-area"),
        ("demo-assist", "合成助办点", "demo-area"),
        ("demo-assist-2", "合成第二助办点", "demo-area"),
    ]
    members = [
        ("desk-clerk", "demo-stall", "stall"),
        ("desk-coordinator", "demo-stall", "coordinator"),
        ("desk-auditor", "demo-stall", "auditor"),
        ("house-reviewer", "demo-registry", "registrar"),
        ("drawing-reviewer", "demo-drawing", "design_reader"),
        ("safety-reviewer", "demo-safety", "safety_reader"),
        ("site-reviewer", "demo-survey", "surveyor"),
        ("assist-clerk", "demo-assist", "stall"),
        ("assist-clerk-2", "demo-assist-2", "stall"),
        ("resident-alpha", None, "resident"),
    ]
    return {
        "offices": [{"code": code, "name": name, "area": area} for code, name, area in offices],
        "people": [{"code": code, "name": f"合成人员 {code}", "role": role, "password": secrets.token_urlsafe(18),
                    **({"office": office} if office else {})} for code, office, role in members],
    }


def material_hash(label):
    return sha256(label.encode("utf-8")).hexdigest()


def ensure(condition, issue):
    if not condition:
        raise RuntimeError(issue)


def confirm_group(now, client, categories, number):
    owner = client["resident-alpha"]
    for kind, reviewer in categories:
        current = owner.call("view-case", "read-version", {"case": "consult-demo"})
        if kind == "drawing" and number == 2:
            text = "更新图样"
        else:
            text = f"合成材料 {kind}"
        document = material_hash(text)
        deposit = owner.call("attach-material", f"deposit-{kind}-{number}", {
            "case": "consult-demo", "version": current["version"], "category": kind, "digest": document,
        })
        permission = f"permit-{kind}-{number}"
        owner.call("grant-review", f"grant-{kind}-{number}", {
            "case": "consult-demo", "version": deposit["version"], "category": kind,
            "reviewer": reviewer, "permission": permission, "expires": now + 960,
        })
        peek = client[reviewer].call("open-review", f"open-{kind}-{number}", {"permission": permission})
        ensure(peek["digest"] == document, "材料披露范围有误")
        client[reviewer].call("enter-finding", f"confirm-{kind}-{number}", {
            "permission": permission, "digest": document, "result": "verified", "reason": "source_confirmed",
        })


def run_workflow(desk, clients, now):
    clerk, owner = clients["desk-clerk"], clients["resident-alpha"]
    auditor, coordinator = clients["desk-auditor"], clients["desk-coordinator"]
    slip = clerk.call("record-consultation", "console-print", {"code": "consult-demo", "topic": "extension"})
    claim = {"consultation": slip["consultation"], "claim_card": slip["claim_card"]}
    consumed = owner.call("claim-consultation", "accept-card", claim)
    ensure(owner.call("claim-consultation", "accept-card", claim) == consumed, "重试未保留认领结果")
    groups = [("household", "house-reviewer"), ("drawing", "drawing-reviewer"), ("safety", "safety-reviewer")]
    confirm_group(now, clients, groups, 1)
    before = owner.call("view-case", "read-before", {"case": consumed["case"]})
    ensure(all(row["status"] == "verified" for row in before["items"]), "首轮材料未全部核验")
    issue = coordinator.call("issue-certificate", "sign-first", {
        "case": consumed["case"], "version": before["version"], "certificate": "first-document",
    })
    ensure(desk.verify(issue)["status"] == "current", "首轮签章无法核对")
    owner.call("reopen-case", "begin-correction", {"case": consumed["case"], "version": before["version"] + 1})
    ensure(desk.verify(issue)["status"] == "historical", "补正后旧公告状态有误")
    confirm_group(now, clients, [("drawing", "drawing-reviewer")], 2)
    after = coordinator.call("view-case", "read-correction", {"case": consumed["case"]})
    ensure(all("digest" not in kind for kind in after["items"]), "协调端看到受控摘要")
    second = coordinator.call("issue-certificate", "sign-second", {
        "case": consumed["case"], "version": after["version"], "certificate": "second-document",
    })
    try:
        clients["safety-reviewer"].call("open-review", "other-field", {"permission": "permit-drawing-2"})
    except Refusal as err:
        ensure(err.code == "forbidden", "跨类别试查结果不符")
    else:
        raise RuntimeError("跨类别读取了未授权材料")
    audits = auditor.call("view-audit", "report-audit", {"limit": 100})
    handoff = owner.call("grant-assist", "grant-assist-first", {
        "case": consumed["case"], "certificate": second["payload"]["certificate"],
        "assist": "assist-permit", "office": "demo-assist", "purpose": "subsidy",
        "categories": ["drawing", "household"], "expires": now + 1800,
    })
    ensure(handoff["state"] == "open", "居民未能授予助办查验许可")
    first = clients["assist-clerk"].call("assist-check", "assist-check-first", {
        "assist": "assist-permit", "purpose": "subsidy", "categories": ["drawing"],
    })
    ensure(first["result"]["categories"] == ["drawing"] and "digest" not in str(first),
           "助办点看到未批准类别或摘要")
    retry = clients["assist-clerk"].call("assist-check", "assist-check-first", {
        "assist": "assist-permit", "purpose": "subsidy", "categories": ["drawing"],
    })
    ensure(retry == first, "助办点重试未保持原结果")
    review = clients["assist-clerk"].call("verify-assist", "assist-review-first", {
        "assist": "assist-permit", "purpose": "subsidy",
        "result": first["result"], "signature": first["signature"],
    })
    ensure(review["valid"], "助办点无法复核已得结果")
    try:
        clients["assist-clerk-2"].call("assist-check", "assist-other-point", {
            "assist": "assist-permit", "purpose": "subsidy",
        })
    except Refusal as err:
        ensure(err.code == "not_found", "异点试查结果不符")
    else:
        raise RuntimeError("其他助办点读取了未经授予的凭据")
    owner.call("grant-assist", "grant-assist-second", {
        "case": consumed["case"], "certificate": second["payload"]["certificate"],
        "assist": "assist-permit-next", "office": "demo-assist", "purpose": "housing",
        "categories": ["safety"], "expires": now + 1800,
    })
    owner.call("revoke-assist", "withdraw-assist", {"assist": "assist-permit-next"})
    try:
        clients["assist-clerk"].call("assist-check", "assist-check-withdrawn", {
            "assist": "assist-permit-next", "purpose": "housing",
        })
    except Refusal as err:
        ensure(err.code == "assist_unavailable", "撤回后仍能查验")
    else:
        raise RuntimeError("撤回后仍取得了查验结果")
    final = desk.inspect()
    ensure(final["ok"] and desk.verify(second)["status"] == "current", "业务状态或审计链核对失败")
    return {"case": consumed["case"], "current": second["payload"], "old": desk.verify(issue),
            "assist": review, "integrity": final, "visible_audit_entries": len(audits["items"])}


def run():
    with TemporaryDirectory(prefix="marketdesk-demo-") as path:
        database = Store(Path(path) / "demo.sqlite3")
        database.initialize()
        fixed = int(time.time())
        service = Desk(database, secrets.token_bytes(32), lambda: fixed)
        manifest = fixture()
        service.import_registry(manifest)
        with Server(0, service) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            try:
                clients = {}
                for person in manifest["people"]:
                    response = Client(server.server_port).post("/v1/session", {
                        "code": person["code"], "password": person["password"],
                    })
                    client = Client(server.server_port, response["session"])
                    client.post("/v1/recheck", {"password": person["password"]})
                    clients[person["code"]] = client
                return run_workflow(service, clients, fixed)
            finally:
                server.shutdown()
                thread.join(timeout=3)
