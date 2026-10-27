"""T99: docs/workers.md must describe both worker runners without inventing pipe.py options.

The doc is for whoever operates `pipeline/pipe.py`. A fabricated flag or env var would send them chasing a
command that does not exist, so every `--flag` and every ENV_VAR mention is checked against pipe.py itself.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "docs/workers.md"
PIPE = ROOT / "pipeline/pipe.py"

FLAG_RE = re.compile(r"(?<![\w-])--[a-z][a-z0-9-]*")
ENV_RE = re.compile(r"\b(?:[A-Z][A-Z0-9]*_)+[A-Z0-9]+\b")


def _doc() -> str:
    return DOC.read_text(encoding="utf-8")


def _pipe() -> str:
    return PIPE.read_text(encoding="utf-8")


def test_doc_exists() -> None:
    assert DOC.is_file()


def test_doc_documents_both_runners() -> None:
    """AC1: both shells are explained, and the default is stated."""
    doc = _doc()
    assert "--runner opencode" in doc
    assert "--runner claude" in doc


def test_doc_names_the_deepseek_model() -> None:
    assert "deepseek-flash" in _doc()


def test_every_documented_flag_exists_in_pipe_py() -> None:
    """AC1: no invented command-line options."""
    pipe = _pipe()
    documented = sorted(set(FLAG_RE.findall(_doc())))
    assert documented, "文档里应该给出可执行的 pipe.py 命令"
    missing = [flag for flag in documented if f'"{flag}"' not in pipe]
    assert missing == [], f"文档里出现了 pipe.py 没有的参数：{missing}"


def test_every_documented_env_var_exists_in_pipe_py() -> None:
    """Edge case: env var names (e.g. ANTHROPIC_BASE_URL, CLAUDE_CONFIG_DIR) must match pipe.py."""
    doc = _doc()
    pipe = _pipe()
    documented = set(ENV_RE.findall(doc))
    # The two names the task singles out must actually be documented.
    assert {"ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR"} <= documented
    missing = sorted(name for name in documented if name not in pipe)
    assert missing == [], f"文档里出现了 pipe.py 没有的环境变量：{missing}"
