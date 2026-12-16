from pathlib import Path
import subprocess
import sys

BASE_DIR = Path(__file__).resolve().parent
SCRIPTS = [
    BASE_DIR / "scripts" / "manage_members.py",
    BASE_DIR / "scripts" / "update_description.py",
]


def main() -> int:
    exit_code = 0
    for script in SCRIPTS:
        rel_path = script.relative_to(BASE_DIR)
        print(f"正在执行: {rel_path}")
        result = subprocess.run([sys.executable, str(script)], cwd=BASE_DIR, check=False)

        if result.returncode != 0:
            print(f"警告: {rel_path} 执行失败 (退出码: {result.returncode})")
            exit_code = result.returncode

        print(f"{rel_path} 执行完成\n")

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
