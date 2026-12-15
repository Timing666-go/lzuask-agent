"""在仓库根目录运行 python test_project.py，追加 --milvus 可验证本地向量服务。"""

import argparse
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parent
REPORTS = ROOT / ".scratch" / "coverage"


@contextmanager
def isolated_database():
    password = secrets.token_hex(16)
    db_name = "lzuask_test_project"
    container = subprocess.check_output([
        "docker", "run", "--rm", "-d", "-p", "127.0.0.1::5432",
        "-e", f"POSTGRES_DB={db_name}", "-e", "POSTGRES_USER=tester",
        "-e", "POSTGRES_PASSWORD", "postgres:17",
    ], env={**os.environ, "POSTGRES_PASSWORD": password}, text=True).strip()
    try:
        for _ in range(60):
            probe = subprocess.run([
                "docker", "exec", container, "pg_isready", "-q", "-h", "127.0.0.1",
                "-U", "tester", "-d", db_name,
            ])
            if probe.returncode == 0:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("临时 PostgreSQL 未能就绪")
        address = subprocess.check_output(["docker", "port", container, "5432/tcp"], text=True).strip()
        host, port = address.rsplit(":", 1)
        if host != "127.0.0.1" or not port.isdigit():
            raise RuntimeError("临时 PostgreSQL 端口映射异常")
        yield {
            "LZU_TEST_DATABASE_URL": f"postgresql+asyncpg://tester:{password}@{address}/{db_name}",
            "DB_HOST": host, "DB_PORT": port, "DB_NAME": db_name, "DB_USER": "tester",
            "DB_PASSWORD": password,
        }
    finally:
        subprocess.run(["docker", "stop", "--timeout", "2", container], check=True, stdout=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--milvus", action="store_true", help="同时运行 Milvus 与 Ollama 附件测试")
    args = parser.parse_args()
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not npm or not shutil.which("uv") or not shutil.which("docker"):
        parser.error("需要 uv、Node.js/npm 和 Docker")
    if not (ROOT / "frontend/node_modules/@vitest/coverage-v8/package.json").is_file():
        parser.error("请在 frontend 目录先执行 npm ci")

    REPORTS.mkdir(parents=True, exist_ok=True)
    with isolated_database() as database:
        env = {
            **os.environ, **database, "DEEPSEEK_API_KEY": "offline-test",
            "BOCHA_API_KEY": "", "QCC_API_KEY": "", "OPENALEX_API_KEY": "",
            "COVERAGE_FILE": str(REPORTS / ".coverage"),
            "LZU_TEST_MILVUS": "1" if args.milvus else "0", "PYTHONUTF8": "1",
        }
        print("运行后端、前端和跨模块测试", flush=True)
        tests = subprocess.run([
            "uv", "run", "--locked", "--with", "pytest-cov==7.0.0", "python", "-m", "pytest",
            "-q", "-rfEs", "--tb=short", "--disable-warnings",
            "-o", "python_files=test_*.py *_test.py project_flow.py",
            "--cov=app", "--cov-branch",
            "--cov-report=html:../.scratch/coverage/backend",
            "--cov-report=json:../.scratch/coverage/backend.json", "tests",
        ], cwd=ROOT / "backend", env=env)

    print("检查前端类型和生产构建", flush=True)
    build = subprocess.run([npm, "run", "build"], cwd=ROOT / "frontend")
    if tests.returncode or build.returncode:
        return 1
    totals = json.loads((REPORTS / "backend.json").read_text(encoding="utf-8"))["totals"]
    print(f"后端行覆盖率 {totals['covered_lines'] / totals['num_statements']:.2%}")
    print(f"后端分支覆盖率 {totals['covered_branches'] / totals['num_branches']:.2%}")
    summary = REPORTS / "frontend" / "coverage-summary.json"
    frontend = json.loads(summary.read_text(encoding="utf-8"))["total"]
    print(f"前端行覆盖率 {frontend['lines']['pct']}%")
    print(f"前端分支覆盖率 {frontend['branches']['pct']}%")
    for project in ("backend", "frontend"):
        report = REPORTS / project / "index.html"
        if not report.is_file():
            raise RuntimeError(f"未生成覆盖报告 {report}")
        print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
