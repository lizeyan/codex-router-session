"""支持 `python3 -m codex_router ...` 直接运行 CLI。"""

from codex_router.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
