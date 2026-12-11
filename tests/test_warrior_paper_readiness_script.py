"""Guard against PowerShell mangling the embedded Python PAPER safety check."""

from pathlib import Path
import re


def test_paper_readiness_python_preflight_is_executable_source():
    script = (
        Path(__file__).resolve().parents[1]
        / "tools"
        / "atlas-warrior-paper-readiness.ps1"
    ).read_text(encoding="utf-8-sig")

    check = re.search(r"\$Check = @'\r?\n(.*?)\r?\n'@", script, re.DOTALL)
    assert check is not None
    compile(check.group(1), "atlas-paper-readiness-preflight.py", "exec")

    # Native argument passing under Windows PowerShell can strip quote marks.
    assert "& $PythonPath -c $Check" not in script
    assert "& $PythonPath $CheckPath" in script
    assert "Set-Content -LiteralPath $CheckPath" in script
    assert "Remove-Item -LiteralPath $CheckPath" in script
