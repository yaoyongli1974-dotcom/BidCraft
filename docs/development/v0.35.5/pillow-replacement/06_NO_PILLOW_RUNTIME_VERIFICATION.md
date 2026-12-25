# 06_NO_PILLOW_RUNTIME_VERIFICATION — 无 Pillow 运行验证

- 阶段：Stage 6（EVALUATION_ONLY）
- 验证脚本：`scripts/security/verify_no_pillow_runtime.py`（AST 扫描 + import 检查 + 依赖树 + 可选 docker 探查）
- 执行日期：2026-12-25

## 1. 验证环境

| 环境 | 路径 | 结果 |
|---|---|---|
| A. 无 Pillow 候选 venv | `/tmp/opencode/poc-venv`（`uv venv --python 3.13` + `uv pip install pytest pydantic PyYAML SQLAlchemy python-docx openpyxl pypdf==7.2.0 httpx typer rich cryptography alembic fastapi uvicorn python-multipart`；未安装 Pillow / qrcode / pdfplumber） | 43 个包；`import PIL` → `ModuleNotFoundError`；`importlib.metadata.version("pillow")` → `PackageNotFoundError`；`uv pip list | grep -i pillow` 无输出 |
| B. 现状生产 venv（基线） | 仓库 `.venv` | Pillow 13.0.0 可导入 |

命令证据（摘要）：

```
$ /tmp/opencode/poc-venv/bin/python -c "import PIL"
ModuleNotFoundError: No module named 'PIL'
$ /tmp/opencode/poc-venv/bin/python -c "import importlib.metadata as m; m.version('pillow')"
PackageNotFoundError
$ /tmp/opencode/poc-venv/bin/python -m pytest -q tests/test_pillow_replacement_poc.py
..................   [100%]     # 18 passed，无 Pillow
$ .venv/bin/python -m pytest -q tests/test_pillow_replacement_poc.py
..................   [100%]     # 18 passed，有 Pillow
```

## 2. 无 Pillow 环境中的 POC 测试

- `tests/test_pillow_replacement_poc.py`：18/18 通过（无 Pillow venv）。
  - 覆盖 5 格式头解析、GIF 帧数、PNG 模式、CMYK/EXIF、截断/CRC/像素上限/可执行伪装、adapter 校验/预算/错误码/DecodedImage 契约、AST 隔离断言、SVG 不安全拒绝、SVG 栅格化（系统后端 Inkscape/ImageMagick，无 Pillow）。
- 说明：无 Pillow venv 未装 `pdfplumber`/`qrcode`/`pillow`，因此**不支持**直接导入 `bidcraft.images`（见下）。

## 3. 生产代码在当前状态下的无 Pillow 表现

- `/tmp/opencode/poc-venv/bin/python -c "import bidcraft.images"` → `ModuleNotFoundError: No module named 'PIL'`（`bidcraft/images.py:31 from PIL import Image, ImageDraw, ImageFont`）。
- 结论：v0.35.5 当前生产代码**无法**在无 Pillow 环境启动/导入 —— 移除 Pillow 是正式迁移任务（本次未做）。
- `verify_no_pillow_runtime.py` 在候选 venv 的输出：
  - `pillow_importable: false`、`pillow_distribution: {}`、`pil_in_sys_modules: false`
  - `production_import_hits`: 5 处（`anonymization.py:243`、`documents/anonymize.py:977`、`images.py:31`、`similarity/image.py:36`、`similarity/image.py:73`）
  - `dependency_tree.pillow_in_tree: false`
  - `status: PILLOW_PRESENT_OR_REFERENCED`（因生产代码仍有 Pillow import，退出码 1）——如实反映“运行时无 Pillow 但生产代码仍需 Pillow”。

在基线 `.venv` 的输出：`pillow_importable: true`、distribution 13.0.0、`pillow_in_tree: true`、5 处 import 命中、`status: PILLOW_PRESENT_OR_REFERENCED`、退出码 1。

## 4. 传递依赖是否重新引入 Pillow

- 候选 venv 的 43 个包逐项检查无 pillow（`uv pip list`）；`uv pip list --python /tmp/opencode/poc-venv/bin/python | grep -i pillow` 无输出。
- 但记录：**当前 uv.lock 生产依赖树中，Pillow 仍由 `pdfplumber 0.11.10`（`Pillow>=12.2.0`）与 `qrcode[pil] 8.2` 传递引入**（`uv tree --frozen` 3 条路径）；移除直接依赖不足以从 lock/镜像中消除 Pillow。
- 候选 venv 未装 `pdfplumber`/`qrcode`，所以“无 Pillow 且无 PDF 依赖”只证明 POC 自身；**不**证明生产依赖树可无 Pillow。

## 5. 开发 / 测试 / 生产依赖区分

| 类别 | 是否含 Pillow | 说明 |
|---|---|---|
| 生产运行依赖 | **是**（直接 + pdfplumber + qrcode[pil]） | `pyproject.toml` 直接 `Pillow>=11`；`[api]` extra `qrcode[pil]`；`pdfplumber` |
| 开发依赖（`[dev]`） | 否（`pytest/pytest-cov/ruff/httpx`） | 但测试代码使用 `PIL`（6 个测试文件）生成 fixture |
| 测试依赖 | 经生产依赖获得的 Pillow | 测试 `importorskip("PIL")` / 直接 `from PIL` |
| 构建依赖（`[build]`/`[desktop]`） | 否 | hatchling / pyinstaller / PySide6 不含 Pillow |
| 构建环境 | 否 | Docker 构建从 uv sync 得到生产依赖（含 Pillow） |

## 6. Docker 镜像验证

- 静态事实：`Dockerfile` 运行时阶段 `uv sync --frozen --no-dev --extra api --extra postgres` → **镜像内包含 Pillow 13.0.0**；apt 包为 `libreoffice-writer python3-uno fonts-noto-cjk poppler-utils tesseract-ocr* postgresql-client`；**无 ImageMagick / Inkscape / rsvg-convert**。
- 本地尝试构建实况（`docker build --network=host -t bidcraft-pillow-baseline:probe -f Dockerfile .`）：webbuild 阶段拉取 node:22-slim 镜像 236s 后，apt 层在 240s 外层超时被取消（`ERROR: failed to build: failed to solve: Canceled: context canceled`，非代码错误，属环境网络限速）。**因此“Docker 独立镜像构建及启动通过”未完成（BLOCKED）**。
- 可用替代证据：
  - `scripts/security/verify_no_pillow_runtime.py --docker <IMAGE>` 已实现镜像内 `import PIL` 探查，但对本地已有镜像（`xiangmu-api:*` 等）探查意义有限（非本次构建产物，且镜像无 `python` 入口/可能不同）；未执行。
  - 本机系统工具版本已记录（tesseract 5.5.0、pdftoppm 25.03.0、ImageMagick 7.1.1、Inkscape 1.4、LibreOffice 26.8.3.1）；仅本地验证，不代表 python:3.13-slim 镜像内的可用性。
- 明确未证：候选（无 Pillow）独立镜像能否构建/启动/健康检查（`/health/live`）——需在有网络权限/足够时间的环境重跑。

## 7. 无 Pillow 环境结论

1. POC 代码与测试可在**无 Pillow** 环境运行通过（18/18）。
2. 生产代码 **当前** 依赖 Pillow，无法在无 Pillow 环境导入/启动；`verify_no_pillow_runtime.py` 如实报告（退出码 1）。
3. 依赖树无 Pillow 仅在“移除直接依赖 + 处理 pdfplumber/qrcode 传递依赖”后才成立，本次未修改锁文件。
4. Docker 镜像无 Pillow 验证 **未完成（环境网络阻断）**；已通过静态依赖树证明现状镜像含 Pillow。

### 最终状态（本阶段）

`BLOCKED`（Docker 构建/启动验证未完成；生产代码仍硬依赖 Pillow）。
