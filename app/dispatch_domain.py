"""分拨点到柜询问域。

一张单（dispatch_tickets 行）代表一次到柜询问。同一桶次日再来是另一张单；
同一张单因信号差在多台柜机上重发，仍沿用原单号，绝不另开新单。
拒收率的分母因此永远是"实际到柜询问单"的数量，而不是扫码/重试次数。
"""

# 柜机台账：编号 -> 码头与初始可接纳状态。容量用于改去向时判断是否还有空位。
TERMINALS = {
    "KD-23": {"district": "East Quay", "capacity": 4},
    "KD-51": {"district": "West Quay", "capacity": 4},
}

# 单的生命周期状态。
TICKET_OPEN = "open"                 # 已询问，尚无拒收、未改去向
TICKET_REJECTED = "rejected"         # 该单登记了一次拒收
TICKET_REROUTED = "rerouted"         # 已确认改去新回收点
TICKET_CLOSED = "closed"             # 停收后不再受理的询问

# 扫码（到柜动作）结果。重试只追加扫码记录，不改变单的数量。
SCAN_DELIVERED = "delivered"         # 正常到柜询问
SCAN_RETRY = "retry"                 # 同号重发（信号差补发）
SCAN_REJECTED = "rejected"           # 该次到柜被拒收
SCAN_TURNED_AWAY = "turned_away"     # 停收生效后被劝离，未产生新单

# 改去向的两种确认渠道，均沿用原单号、不另算一次询问。
CONFIRM_CABINET = "cabinet"          # 认柜机当场确认的新去向
CONFIRM_TELLER = "teller"            # 柜员核过纸单后确认的去向
CONFIRMATIONS = (CONFIRM_CABINET, CONFIRM_TELLER)

# 旧纸单在各种状态下仍可办理的事项，供同号查询答复司机。
PAPER_CAPABILITIES = {
    TICKET_OPEN: ["reject_backfill", "reroute"],
    TICKET_REJECTED: ["reroute"],
    TICKET_REROUTED: [],
    TICKET_CLOSED: ["reject_backfill"],
}

DEFAULT_SHIFT = "east-quay-day"
