from dataclasses import dataclass


def number(value, field, low=0, high=100000):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{field}须为範围内整数")
    return value


def labels(value, field):
    if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
        raise ValueError(f"{field}须为字符串数组")
    return set(value)


@dataclass(frozen=True)
class Redemption:
    owner: str
    serial: str
    mouth: str
    beverage: str
    quantity: int
    district: str

    @classmethod
    def parse(cls, row):
        parts = [row.get(key) for key in ("owner", "serial", "mouth", "beverage", "district")]
        if not all(isinstance(part, str) and part.strip() for part in parts):
            raise ValueError("桶身识别、所有者或回收地缺失")
        owner, serial, mouth, beverage, district = parts
        return cls(owner, serial, mouth, beverage, number(row.get("quantity"), "桶数", 1, 500), district)


def recall(request, record, policy):
    if record.get("kind") != "acceptor" or record.get("suspended") is not False:
        return None
    if request.owner not in labels(record["owners"], "持有所有权品牌"):
        return None
    if request.beverage not in labels(record["beverages"], "允许的上次盛装"):
        return None
    if record.get("food_safe") is not True or request.quantity > number(record["capacity"], "空桶余量"):
        return None
    mouths = labels(record["mouths"], "承接接口")
    direct = request.mouth in mouths
    adapt = labels(policy["mouth_equivalence"].get(request.mouth, []), "兼容接口") & mouths
    serial = request.serial in labels(record["verified_serials"], "已登记桶序号")
    # Serial-channel recall establishes provenance but cannot bypass physical interface validation.
    if not direct and not adapt:
        return None
    district = request.district == record.get("district")
    channels = [name for condition, name in ((serial, "registered_serial"), (direct, "mouth"),
                (bool(adapt), "certified_equivalent"), (district, "local_district")) if condition]
    amount = number(record["deposit_cents"], "押金分") * request.quantity
    score = (4 * serial + 2 * direct + district, amount)
    return score, {"id": record["id"], "channels": channels, "deposit_cents": amount,
                   "quantity": request.quantity, "owner": request.owner,
                   "mouth": request.mouth if direct else sorted(adapt)[0], "district": record["district"]}
