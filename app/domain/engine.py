from .matching import Redemption, recall


def evaluate(query, records, policy, context):
    request = Redemption.parse(query)
    if query.get("empty") is not True:
        if type(query.get("empty")) is not bool:
            raise ValueError("须明确回收桶已清空")
        return {"items": [], "status": "needs_emptying"}
    matches, invalid = [], 0
    redeemed = {row.get("serial") for row in records if row.get("kind") == "redeemed"}
    if request.serial in redeemed:
        return {"items": [], "status": "already_redeemed"}
    for row in records:
        try:
            item = recall(request, row, policy)
            if item is not None:
                matches.append(item)
        except (ValueError, KeyError, TypeError):
            invalid += 1
    matches.sort(key=lambda item: (-item[0][0], -item[0][1], item[1]["id"]))
    return {"items": [item for _, item in matches[:policy["max_options"]]],
            "status": "matched" if matches else "no_redemption", "malformed_acceptors": invalid}
