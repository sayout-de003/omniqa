# PyInstaller: the local agent and the MCP server in one folder, without Python on the person's computer.
#   pip install -c infrastructure/constraints.txt -e '.[worker]' pyinstaller
#   pyinstaller --distpath apps/desktop/agent/dist --workpath apps/desktop/agent/work apps/desktop/agent/omniqa-agent.spec
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules, copy_metadata

# An editable install finds our packages through an import hook, which PyInstaller does not follow.
ROOT = Path(SPECPATH).parents[2]
SOURCES = [str(ROOT / d) for d in ("packages/contracts", "workers", "apps/cli")]
GRAMMARS = ["python", "javascript", "typescript", "java", "go", "rust", "php", "c_sharp"]
datas = collect_data_files("omniqa_worker", include_py_files=True) + copy_metadata("omniqa") + copy_metadata("opentelemetry-api", recursive=True)
hidden = [m for p in ("omniqa_worker", "omniqa_contracts", "omniqa_cli") for m in collect_submodules(p)]
hidden += ["opentelemetry.context.contextvars_context", "tree_sitter"]
binaries = []
for package in ["playwright", *(f"tree_sitter_{g}" for g in GRAMMARS)]:
    d, b, h = collect_all(package)
    datas, binaries, hidden = datas + d, binaries + b, hidden + h

a = Analysis(["entry.py"], pathex=SOURCES, datas=datas, binaries=binaries, hiddenimports=hidden,
             excludes=["omniqa", "tkinter", "boto3", "botocore", "reportlab", "temporalio", "anthropic", "pytest", "IPython"])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, exclude_binaries=True, name="omniqa-agent", console=True, upx=False)
COLLECT(exe, a.binaries, a.datas, name="omniqa-agent", upx=False)
