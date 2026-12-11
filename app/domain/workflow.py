import hashlib

from .engine import evaluate
from .matching import number


def apply(command, payload, records, policy, context):
    index = {row["id"]: row for row in records if row.get("kind") == "acceptor"}
    key = payload.get("acceptor")
    if not isinstance(key, str) or key not in index:
        raise ValueError("回收商不存在")
    current = index[key]
    revision = number(payload.get("revision"), "修订版次", 1)
    if revision != current["revision"]:
        raise ValueError("回收商状态已变化")
    if command == "suspend_acceptor":
        reason = payload.get("reason")
        if current["suspended"] or not isinstance(reason, str) or len(reason.strip()) < 3:
            raise ValueError("须提供有效停收说明")
        updated = {**current, "suspended": True, "revision": revision + 1, "reason": reason}
        return {"changes": [updated], "response": {"acceptor": key, "state": "suspended"}}
    if command == "redeem":
        request = payload.get("request")
        if not isinstance(request, dict) or request.get("quantity") != 1:
            raise ValueError("每张兑付凭证仅对应单桶唯一序号")
        matches = {item["id"]: item for item in evaluate(request, records, policy, context)["items"]}
        if key not in matches:
            raise ValueError("当前不具备安全兑付条件")
        match = matches[key]
        receipt = hashlib.sha256(request["serial"].encode()).hexdigest()[:24]
        updated = {**current, "capacity": current["capacity"] - 1, "revision": revision + 1}
        audit = {"id": "redemption-" + receipt, "kind": "redeemed", "serial": request["serial"],
                 "owner": request["owner"], "acceptor": key, "deposit_cents": match["deposit_cents"]}
        return {"changes": [updated, audit], "response": audit}
    raise ValueError("未知兑付操作")
