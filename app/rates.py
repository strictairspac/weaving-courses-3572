"""精确完成率对比。

旧版与新版的完成率可能相差极小（例如 1600/1601 与 1601/1602），浮点四舍五入后会
被误报成“持平”。这里保留分子分母，用交叉相乘做精确比较，浮点仅用于展示。
"""
from dataclasses import dataclass

from app.jsoncodec import integer


@dataclass(frozen=True)
class Rate:
    completed: int
    receipts: int

    @classmethod
    def of(cls, completed, receipts):
        return cls(integer(completed, "completed", 0), integer(receipts, "receipts", 0))

    def __post_init__(self):
        if self.completed > self.receipts:
            raise ValueError("completed receipts cannot exceed total receipts")

    @property
    def is_empty(self):
        return self.receipts == 0

    @property
    def display(self):
        """仅供展示的近似小数，不参与升降判定。"""
        return round(self.completed / self.receipts, 6) if self.receipts else None

    def as_dict(self):
        return {"completed": self.completed, "receipts": self.receipts,
                "rate": self.display}

    def compare(self, other):
        """返回精确比较结果：1 表示 self 更高，-1 更低，0 持平。

        没有任何回执的版本无法判定，返回 None。
        """
        if self.is_empty or other.is_empty:
            return None
        left = self.completed * other.receipts
        right = other.completed * self.receipts
        if left > right:
            return 1
        if left < right:
            return -1
        return 0


def exact_difference(left, right):
    """精确差值（left - right），任一版本无回执时返回 None。"""
    if left.is_empty or right.is_empty:
        return None
    numerator = left.completed * right.receipts - right.completed * left.receipts
    denominator = left.receipts * right.receipts
    return {"numerator": numerator, "denominator": denominator,
            "rounded": round(numerator / denominator, 9)}
