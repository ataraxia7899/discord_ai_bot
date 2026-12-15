import argparse
from pathlib import Path

from src.backup import restore
from src.store import Store

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in ("backup", "current", "destination"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    if not args.current.is_file():
        parser.error("삭제 이력 확인용 기존 DB가 필요합니다")
    restore(args.backup, args.destination, Store(args.current))
