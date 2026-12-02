"""PII 探测器：正则、校验位、阈值与单列单结论。"""

from __future__ import annotations

from vestige.pii import (
    id_card_ok,
    luhn_ok,
    looks_like_address,
    looks_like_name,
    scan_values,
)


def test_luhn_accepts_known_card():
    assert luhn_ok("4111111111111111")
    assert not luhn_ok("4111111111111112")


def test_id_card_checksum():
    assert id_card_ok("11010519491231002X")
    assert not id_card_ok("110105194912310021")
    assert not id_card_ok("1101051949123100")


def test_name_and_address_heuristics():
    assert looks_like_name("张三")
    assert not looks_like_name("Alice")
    assert looks_like_address("上海市浦东新区世纪大道100号")
    assert not looks_like_address("浦东")


def test_scan_email_column():
    values = [f"user{i}@example.com" for i in range(10)]
    results = scan_values(values)
    assert len(results) == 1
    assert results[0].category == "email"
    assert results[0].confidence > 0.9
    assert results[0].matches == 10


def test_scan_requires_threshold():
    values = ["alice@example.com"] + ["not-an-email"] * 4
    assert scan_values(values) == [], "20% 命中率不应触发发现"


def test_scan_phone_and_card():
    phones = ["13800001111", "13900002222", "13700003333"]
    assert scan_values(phones)[0].category == "phone_cn"
    cards = ["4111111111111111", "5500005555555559", "4012888888881881"]
    assert scan_values(cards)[0].category == "bank_card"


def test_scan_empty_column():
    assert scan_values([]) == []
    assert scan_values([None, "", "  "]) == []


def test_scan_ipv4_rejects_out_of_range():
    assert scan_values(["10.0.0.1", "192.168.1.2", "8.8.8.8"])[0].category == "ipv4"
    assert scan_values(["999.1.1.1", "1.2.3"]) == []


def test_masked_examples_do_not_leak_full_value():
    results = scan_values(["alice@example.com"] * 3)
    assert results[0].examples_hashed
    assert "alice" not in "".join(results[0].examples_hashed)


def test_single_conclusion_per_column():
    """一列同时像手机号和银行卡时，只保留覆盖率最高的结论，避免互斥裁定。"""
    values = ["13800001111"] * 5
    results = scan_values(values)
    assert len(results) == 1
