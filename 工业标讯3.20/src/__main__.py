"""支持作为 python3 tender_workbench.pyz 直接运行的入口。"""
import sys
from app import main

if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)
