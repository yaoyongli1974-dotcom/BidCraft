#!/usr/bin/env python3
"""Verify a Python runtime has no Pillow, and scan production modules for PIL imports.

Task: BIDCRAFT-V0.35.5-PILLOW-REPLACEMENT-POC-01 (Stage 6, read-only verifier).
This script does not change dependencies or production code. It is intended to
be run inside a *candidate* environment (e.g. a venv or container without
Pillow) as well as inside the current production venv (where it is expected to
report Pillow present and imports found — that is the honest baseline).

Usage:
    python scripts/security/verify_no_pillow_runtime.py [--json] [--docker IMAGE]

Checks:
  1. Current interpreter: is Pillow importable (`import PIL`)?
  2. Is Pillow in the installed distribution set (importlib.metadata)?
  3. Is `PIL` in sys.modules after importing the production image modules?
  4. Static scan of the production package for `PIL` imports (AST-based,
     catches dynamic `importlib.import_module("PIL...")` string constants).
  5. Dependency tree (via `uv tree --frozen` or `pip list`) mentions Pillow.
  6. Optional: `docker run --rm IMAGE python -c "import PIL"` exits non-zero.

Exit status: 0 when the environment is Pillow-free AND no production imports
are found; 1 otherwise (including the expected "Pillow still present" case).
"""

from __future__ import annotations

import argparse
import ast
import importlib
import importlib.metadata
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PRODUCTION_PACKAGE = ROOT / "bidcraft"
PRODUCTION_MODULES = (
    "bidcraft.images",
    "bidcraft.anonymization",
    "bidcraft.documents.anonymize",
    "bidcraft.similarity.image",
    "bidcraft.parsing.ocr",
)


def check_importable() -> bool:
    try:
        import PIL  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


def check_distribution() -> dict:
    found = {}
    for dist in ("pillow", "Pillow"):
        try:
            meta = importlib.metadata.distribution(dist)
        except importlib.metadata.PackageNotFoundError:
            continue
        found["name"] = meta.metadata.get("Name")
        found["version"] = meta.version
        found["location"] = str(getattr(meta, "_path", ""))
    return found


def check_imported_modules() -> list[str]:
    hits = []
    for name in PRODUCTION_MODULES:
        try:
            importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001
            hits.append(f"import_failed:{name}:{type(exc).__name__}")
    return hits


def scan_production_imports() -> list[dict]:
    hits: list[dict] = []
    for path in sorted(PRODUCTION_PACKAGE.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError, OSError):
            continue
        rel = str(path.relative_to(ROOT))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "PIL" or alias.name.startswith("PIL."):
                        hits.append(
                            {
                                "path": rel,
                                "line": node.lineno,
                                "kind": "import",
                                "target": alias.name,
                            }
                        )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "PIL" or mod.startswith("PIL."):
                    hits.append({"path": rel, "line": node.lineno, "kind": "from", "target": mod})
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                value = node.value.strip()
                if value == "PIL" or value.startswith("PIL."):
                    # string constant; only interesting with import_module/__import__ nearby
                    hits.append(
                        {"path": rel, "line": node.lineno, "kind": "string", "target": value}
                    )
    # A string constant is not a proven import; keep it flagged for review.
    return hits


def check_dependency_tree() -> dict:
    result: dict = {"method": None, "pillow_in_tree": None, "raw": ""}
    uv = shutil.which("uv")
    if uv and (ROOT / "uv.lock").is_file():
        proc = subprocess.run(
            [uv, "tree", "--frozen"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode == 0:
            lines = [ln for ln in proc.stdout.splitlines() if "pillow" in ln.lower()]
            result = {
                "method": "uv tree --frozen",
                "pillow_in_tree": bool(lines),
                "raw": "\n".join(lines),
            }
            return result
    for command in (
        ["pip", "list", "--format=json"],
        [sys.executable, "-m", "pip", "list", "--format=json"],
    ):
        try:
            proc = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode == 0:
            try:
                items = json.loads(proc.stdout or "[]")
            except json.JSONDecodeError:
                continue
            lines = [
                f"{i['name']}=={i['version']}"
                for i in items
                if "pillow" in i.get("name", "").lower()
            ]
            result = {
                "method": " ".join(command),
                "pillow_in_tree": bool(lines),
                "raw": "\n".join(lines),
            }
            return result
    return result


def check_docker(image: str) -> dict:
    docker = shutil.which("docker")
    if not docker:
        return {"checked": False, "reason": "docker_not_found"}
    try:
        proc = subprocess.run(
            [docker, "run", "--rm", "--entrypoint", "python", image, "-c", "import PIL"],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"checked": False, "reason": type(exc).__name__}
    return {
        "checked": True,
        "image": image,
        "pillow_importable": proc.returncode == 0,
        "returncode": proc.returncode,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--docker", default=None, help="image to probe for Pillow")
    parser.add_argument("--docker-only", action="store_true")
    args = parser.parse_args()

    report: dict = {"python": sys.executable, "version": sys.version.split()[0]}
    if not args.docker_only:
        report["pillow_importable"] = check_importable()
        report["pillow_distribution"] = check_distribution()
        report["import_failures"] = check_imported_modules()
        report["pil_in_sys_modules"] = any(
            name == "PIL" or name.startswith("PIL.") for name in sys.modules
        )
        report["production_import_hits"] = scan_production_imports()
        report["dependency_tree"] = check_dependency_tree()
    if args.docker:
        report["docker"] = check_docker(args.docker)

    pillow_free = (
        not report.get("pillow_importable", True)
        and not report.get("pillow_distribution")
        and not report.get("pil_in_sys_modules", True)
        and not report.get("production_import_hits")
        and report.get("dependency_tree", {}).get("pillow_in_tree") in (False, None)
    )
    if args.docker_only:
        pillow_free = report.get("docker", {}).get("pillow_importable") is False
    report["pillow_free_runtime"] = pillow_free
    report["status"] = "PILLOW_FREE" if pillow_free else "PILLOW_PRESENT_OR_REFERENCED"

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"python: {report['python']} ({report['version']})")
        if not args.docker_only:
            print(f"pillow importable: {report['pillow_importable']}")
            print(f"pillow distribution: {report['pillow_distribution'] or 'none'}")
            print(f"PIL in sys.modules after prod imports: {report['pil_in_sys_modules']}")
            print(f"production PIL import hits: {len(report['production_import_hits'])}")
            for hit in report["production_import_hits"][:20]:
                print(f"  {hit['path']}:{hit['line']} [{hit['kind']}] {hit['target']}")
            tree = report["dependency_tree"]
            print(f"dependency tree ({tree.get('method')}): pillow={tree.get('pillow_in_tree')}")
        if args.docker:
            print(f"docker: {json.dumps(report['docker'], ensure_ascii=False)}")
        print(f"status: {report['status']}")
    return 0 if pillow_free else 1


if __name__ == "__main__":
    raise SystemExit(main())
