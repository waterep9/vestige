"""字段级血缘闭包 —— 整个系统的"影响面"计算核心。

为什么要字段级而不是表级：一个订单表里同时有手机号、金额、备注，
表级血缘会把"只做金额汇总"的下游也拉进删除范围，导致过度删除；
字段级血缘 + 边的 erasable 语义才能区分"复制/派生"与"聚合匿名化"。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

# 边语义：
#   copy    —— 原样复制（下游仍有可定位到个人的副本，必须处理）
#   derive  —— 派生（如由手机号算出哈希前缀，仍可定位，必须处理）
#   join    —— 关联扩宽（把主体维度带进宽表，必须处理）
#   aggregate —— 聚合/匿名化（不可再定位到个人，法定豁免，且穿透终止）
ERASABLE_TRANSFORMS = {"copy", "derive", "join"}


@dataclass
class ClosureNode:
    field_id: str
    role: str  # locator | derived | exempt | unconfirmed
    depth: int
    reason: str = ""


@dataclass
class ClosureResult:
    nodes: dict[str, ClosureNode] = field(default_factory=dict)
    edges: list[tuple[str, str, str]] = field(default_factory=list)
    cycles: list[list[str]] = field(default_factory=list)
    truncated: list[str] = field(default_factory=list)

    def by_role(self, role: str) -> list[str]:
        return [fid for fid, node in self.nodes.items() if node.role == role]

    @property
    def depth(self) -> int:
        return max((n.depth for n in self.nodes.values()), default=0)


def load_graph(conn: sqlite3.Connection) -> tuple[dict[str, dict], dict[str, list[dict]]]:
    """把字段与边一次性读进内存。

    目录规模（万级字段）下单次 BFS 全内存遍历比递归 SQL 快两个数量级，
    代价是每次请求多一次全表扫；字段数上到百万级时应换成按需查询 + 缓存。
    """
    fields = {}
    for row in conn.execute(
        "SELECT f.id, f.dataset_id, f.name, f.pii_category, f.erasable, f.confirmed,"
        "       f.is_locator, d.system_id, d.name AS dataset_name, s.name AS system_name"
        "  FROM fields f"
        "  JOIN datasets d ON d.id = f.dataset_id"
        "  JOIN systems s ON s.id = d.system_id"
    ):
        fields[row["id"]] = dict(row)
    edges: dict[str, list[dict]] = {}
    for row in conn.execute("SELECT id, from_field, to_field, transform, erasable, note FROM lineage"):
        edges.setdefault(row["from_field"], []).append(dict(row))
    for bucket in edges.values():
        bucket.sort(key=lambda e: e["to_field"])
    return fields, edges


def closure(
    conn: sqlite3.Connection,
    seeds: list[str],
    *,
    max_depth: int = 12,
    max_nodes: int = 4000,
) -> ClosureResult:
    """从主体标识字段出发做有向闭包。

    规则（每一条都对应一个真实合规判断）：
    1. 种子字段 role=locator，depth=0；
    2. 边的 erasable=0（聚合匿名化）时目标字段记 exempt 并**终止穿透**——
       匿名化之后的下游不再属于该主体的个人数据；
    3. 目标字段 confirmed=0 时记 unconfirmed 并终止穿透——
       未确认 PII 的字段不进删除范围（避免误删），但必须作为风险项暴露给评审；
    4. 环用祖先链检测，记录后跳过，不会死循环。
    """
    fields, edges = load_graph(conn)
    result = ClosureResult()
    order: list[str] = []
    parent: dict[str, str] = {}
    queue: list[tuple[str, int]] = []

    for seed in seeds:
        if seed not in fields:
            continue
        if seed in result.nodes:
            continue
        result.nodes[seed] = ClosureNode(field_id=seed, role="locator", depth=0)
        parent[seed] = ""
        order.append(seed)
        queue.append((seed, 0))

    head = 0
    while head < len(queue):
        current, depth = queue[head]
        head += 1
        if depth >= max_depth or len(result.nodes) >= max_nodes:
            result.truncated.append(current)
            continue
        for edge in edges.get(current, []):
            target = edge["to_field"]
            if target not in fields:
                continue
            result.edges.append((current, target, edge["transform"]))
            if target in result.nodes:
                # 已访问：如果目标是当前节点的祖先，就是一个真实环
                if _is_ancestor(parent, current, target):
                    cycle = _path_to(parent, current) + [target]
                    if cycle not in result.cycles:
                        result.cycles.append(cycle)
                continue
            if edge["erasable"] == 0 or edge["transform"] not in ERASABLE_TRANSFORMS:
                result.nodes[target] = ClosureNode(
                    field_id=target,
                    role="exempt",
                    depth=depth + 1,
                    reason=f"{edge['transform']} 聚合匿名化，不可定位到个人",
                )
                continue
            if not fields[target]["confirmed"]:
                result.nodes[target] = ClosureNode(
                    field_id=target,
                    role="unconfirmed",
                    depth=depth + 1,
                    reason="下游字段未确认 PII 分类，需先完成发现确认",
                )
                result.truncated.append(target)
                continue
            result.nodes[target] = ClosureNode(
                field_id=target, role="derived", depth=depth + 1, reason=edge["transform"]
            )
            parent[target] = current
            queue.append((target, depth + 1))
            order.append(target)

    return result


def _path_to(parent: dict[str, str], node: str) -> list[str]:
    path = [node]
    cursor = parent.get(node, "")
    guard = 0
    while cursor and guard < 64:
        path.append(cursor)
        cursor = parent.get(cursor, "")
        guard += 1
    return list(reversed(path))


def _is_ancestor(parent: dict[str, str], node: str, candidate: str) -> bool:
    cursor = node
    guard = 0
    while cursor and guard < 64:
        if cursor == candidate:
            return True
        cursor = parent.get(cursor, "")
        guard += 1
    return False


def cycles(conn: sqlite3.Connection) -> list[list[str]]:
    """全图环检测（用于目录健康检查，不依赖具体主体）。"""
    fields, edges = load_graph(conn)
    color: dict[str, int] = {}
    found: list[list[str]] = []

    def dfs(node: str, stack: list[str]) -> None:
        color[node] = 1
        stack.append(node)
        for edge in edges.get(node, []):
            nxt = edge["to_field"]
            if nxt not in fields:
                continue
            if color.get(nxt) == 1:
                idx = stack.index(nxt)
                cycle = stack[idx:] + [nxt]
                if cycle not in found:
                    found.append(cycle)
            elif color.get(nxt, 0) == 0:
                dfs(nxt, stack)
        stack.pop()
        color[node] = 2

    for fid in fields:
        if color.get(fid, 0) == 0:
            dfs(fid, [])
    return found
