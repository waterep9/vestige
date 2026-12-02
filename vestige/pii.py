"""PII 探测器：采样值 → (类别, 置信度, 命中数)。

只做"候选发现"，不做最终裁定：任何命中都要经过人工确认才会写入字段的
pii_category，因为误判会直接导致过度删除或漏删——两类事故在合规场景下都不可接受。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
PHONE_CN_RE = re.compile(r"^1[3-9]\d{9}$")
ID_CN_RE = re.compile(r"^\d{17}[\dXx]$")
CARD_RE = re.compile(r"^\d{13,19}$")
IPV4_RE = re.compile(r"^(\d{1,3}\.){3}\d{1,3}$")
ADDRESS_HINTS = ("省", "市", "区", "县", "路", "街", "号", "室", "大道")
SURNAMES = set(
    "赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜"
    "戚谢邹喻柏水窦章云苏潘葛奚范彭郎鲁韦昌马苗凤花方俞任袁柳唐罗薛雷"
    "贺倪汤滕殷毕郝邬安常乐于时傅皮齐康伍余元卜顾孟平黄和穆萧尹姚邵"
)

# 直接标识符：可以唯一定位到某个自然人，作为血缘闭包的种子
DIRECT_CATEGORIES = {"email", "phone_cn", "national_id_cn", "bank_card", "person_name"}


@dataclass
class Detection:
    detector: str
    category: str
    matches: int
    sampled: int
    confidence: float
    examples_hashed: list[str]

    @property
    def ratio(self) -> float:
        return self.matches / self.sampled if self.sampled else 0.0


def luhn_ok(digits: str) -> bool:
    total = 0
    reverse = digits[::-1]
    for idx, ch in enumerate(reverse):
        if not ch.isdigit():
            return False
        value = int(ch)
        if idx % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def id_card_ok(value: str) -> bool:
    """GB 11643-1999 校验位（ISO 7064 MOD 11-2）。"""
    if not ID_CN_RE.match(value):
        return False
    weights = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
    checks = "10X98765432"
    total = sum(int(value[i]) * weights[i] for i in range(17))
    return checks[total % 11] == value[17].upper()


def ip_ok(value: str) -> bool:
    if not IPV4_RE.match(value):
        return False
    return all(0 <= int(part) <= 255 for part in value.split("."))


def looks_like_name(value: str) -> bool:
    return 2 <= len(value) <= 4 and value[0] in SURNAMES and all("\u4e00" <= ch <= "\u9fff" for ch in value)


def looks_like_address(value: str) -> bool:
    return len(value) >= 8 and any(hint in value for hint in ADDRESS_HINTS)


DETECTORS: list[tuple[str, str]] = [
    ("email_v1", "email"),
    ("phone_cn_v1", "phone_cn"),
    ("national_id_cn_v1", "national_id_cn"),
    ("bank_card_v1", "bank_card"),
    ("ipv4_v1", "ipv4"),
    ("person_name_v1", "person_name"),
    ("address_cn_v1", "address"),
]


def _match(detector: str, value: str) -> bool:
    if detector == "email_v1":
        return bool(EMAIL_RE.match(value))
    if detector == "phone_cn_v1":
        return bool(PHONE_CN_RE.match(value))
    if detector == "national_id_cn_v1":
        return id_card_ok(value)
    if detector == "bank_card_v1":
        return bool(CARD_RE.match(value)) and luhn_ok(value)
    if detector == "ipv4_v1":
        return ip_ok(value)
    if detector == "person_name_v1":
        return looks_like_name(value)
    if detector == "address_cn_v1":
        return looks_like_address(value)
    return False


def scan_values(values: list[str]) -> list[Detection]:
    """对一列的采样值跑全部探测器，返回超过阈值的候选。

    阈值取 0.6 而不是 0.8：形如 `user_email` 的列偶尔有空值，
    真实命中率很难到 0.9；宁可多报给人工，也不要漏。
    """
    sample = [str(v).strip() for v in values if v is not None and str(v).strip()]
    if not sample:
        return []
    results: list[Detection] = []
    for detector, category in DETECTORS:
        hits = [v for v in sample if _match(detector, v)]
        ratio = len(hits) / len(sample)
        if ratio >= 0.6:
            confidence = round(min(0.99, 0.55 + 0.45 * ratio), 4)
            results.append(
                Detection(
                    detector=detector,
                    category=category,
                    matches=len(hits),
                    sampled=len(sample),
                    confidence=confidence,
                    examples_hashed=[_mask(v) for v in hits[:3]],
                )
            )
    # 同一列多个探测器命中时只保留覆盖率最高的那一个，避免一列产出多条互斥结论
    results.sort(key=lambda d: (-d.ratio, d.detector))
    return results[:1] if results else []


def _mask(value: str) -> str:
    if len(value) <= 4:
        return "***"
    return value[:2] + "***" + value[-2:]
