"""允许通过 ``python -m campus_agent`` 启动 CLI。"""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
