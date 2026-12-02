"""命令行入口：`python -m vestige.cli serve|seed|token`。"""

from __future__ import annotations

import argparse
import sys

from .config import Settings
from .db import Database
from .main import BOOTSTRAP_SCOPES, bootstrap_token
from .security import issue_token
from .seed import seed


def _open(settings: Settings) -> Database:
    db = Database(settings)
    db.init_schema()
    return db


def cmd_seed(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    db = _open(settings)
    plaintext = bootstrap_token(db, settings.token_file)
    result = seed(db, "cli")
    print(f"数据目录: {settings.db_path.parent}")
    print(f"演示数据: {result}")
    if plaintext:
        print(f"引导令牌已写入: {settings.token_file}")
    print(f"令牌文件内容: {settings.token_file.read_text(encoding='utf-8').strip()}")
    return 0


def cmd_token(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    db = _open(settings)
    scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
    token_id, plaintext = issue_token(db, args.label, scopes)
    print(f"token_id={token_id}")
    print(f"token={plaintext}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    uvicorn.run(
        "vestige.main:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        log_level=args.log_level,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vestige", description="数据主体权利编排与可验证删除平台")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="启动 HTTP 服务")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8080)
    p_serve.add_argument("--log-level", default="info")
    p_serve.set_defaults(func=cmd_serve)

    p_seed = sub.add_parser("seed", help="初始化数据库并装载演示数据")
    p_seed.set_defaults(func=cmd_seed)

    p_token = sub.add_parser("token", help="签发令牌")
    p_token.add_argument("--label", default="cli-token")
    p_token.add_argument("--scopes", default=",".join(BOOTSTRAP_SCOPES))
    p_token.set_defaults(func=cmd_token)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
