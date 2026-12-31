#!/usr/bin/env python3
"""Распаковывает архив обновления и кладёт файлы в корень репозитория: существующие заменяет, новые создаёт.

  python tools/apply_update.py updates/update.zip            # применить
  python tools/apply_update.py updates/update.zip --dry-run  # только показать, что изменится

Правила:
  * единственная общая папка верхнего уровня (patrick-hunter-main/) отбрасывается;
  * пути с «..» и абсолютные пути отвергаются (защита от zip-slip);
  * .git, .github, tools, updates, .env и __pycache__ из архива не копируются;
  * файлы с тем же содержимым не трогаются; удалять файлы архив не может.
"""
import argparse
import hashlib
import sys
import zipfile
from pathlib import PurePosixPath
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_TOP = {".git", ".github", "tools", "updates"}
SKIP_NAMES = {".env", ".DS_Store"}


def clean_members(z: zipfile.ZipFile):
    names = [i for i in z.infolist() if not i.is_dir() and not i.filename.startswith("__MACOSX/")]
    tops = {PurePosixPath(i.filename).parts[0] for i in names if len(PurePosixPath(i.filename).parts) > 1}
    root_files = [i for i in names if len(PurePosixPath(i.filename).parts) == 1]
    strip = len(tops) == 1 and not root_files
    for info in names:
        parts = PurePosixPath(info.filename).parts
        if strip:
            parts = parts[1:]
        if not parts:
            continue
        if PurePosixPath(info.filename).is_absolute() or ".." in parts or "\\" in info.filename:
            raise SystemExit(f"Небезопасный путь в архиве: {info.filename}")
        if parts[0] in SKIP_TOP or "__pycache__" in parts or parts[-1] in SKIP_NAMES or parts[-1].endswith(".pyc"):
            continue
        yield info, Path(*parts)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("archive")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    path = Path(args.archive)
    if not zipfile.is_zipfile(path):
        print(f"Не zip-архив: {path}")
        return 2
    added, changed, same = [], [], 0
    with zipfile.ZipFile(path) as z:
        for info, rel in clean_members(z):
            data = z.read(info)
            dest = (ROOT / rel).resolve()
            if ROOT not in dest.parents:
                raise SystemExit(f"Путь выходит за репозиторий: {rel}")
            if dest.exists():
                if hashlib.sha256(dest.read_bytes()).digest() == hashlib.sha256(data).digest():
                    same += 1
                    continue
                changed.append(str(rel))
            else:
                added.append(str(rel))
            if not args.dry_run:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
    print(("[пробный запуск] " if args.dry_run else "") +
          f"создано: {len(added)}, заменено: {len(changed)}, без изменений: {same}")
    for p in added:
        print("  + " + p)
    for p in changed:
        print("  ~ " + p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
