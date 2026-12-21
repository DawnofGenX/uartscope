"""Audit and regression tests for the Linear Obsidian + Geist Mono theme."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import uartscope_theme  # noqa: E402


def test_cli_audit_passes() -> None:
    """`python3 -m uartscope_theme --audit` must exit 0 with zero drift."""
    proc = subprocess.run(
        [sys.executable, "-m", "uartscope_theme", "--audit"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "DRIFT" not in proc.stdout
    assert "all 22 pairs hold" in proc.stdout


def test_no_warm_sand_leaks() -> None:
    """No hardcoded warm-sand rgba(176,174,165,...) values remain."""
    css = uartscope_theme.build_css()
    quasar_css = uartscope_theme.build_quasar_overrides()
    source = (REPO_ROOT / "uartscope_theme.py").read_text(encoding="utf-8")
    for label, blob in (("build_css", css), ("quasar", quasar_css), ("source", source)):
        assert "rgba(176,174,165" not in blob, f"warm-sand leak in {label}"


def test_no_duplicate_selectors_or_keyframes() -> None:
    """`.us-metric` and `@keyframes us-pulse` must each be defined once."""
    css = uartscope_theme.build_css()
    assert len(re.findall(r"\.us-metric\s*\{", css)) == 1
    assert len(re.findall(r"@keyframes\s+us-pulse\b(?!-ring)", css)) == 1
    assert len(re.findall(r"@keyframes\s+us-pulse-ring\b", css)) == 1


def test_linear_obsidian_tokens_and_exports() -> None:
    """Verify key Linear Obsidian + Geist Mono tokens and exported CSS rules."""
    assert uartscope_theme.SURFACE["base"] == "#08090a"
    assert uartscope_theme.SURFACE["panel"] == "#0f1011"
    assert uartscope_theme.ACCENT["base"] == "#5e6ad2"
    assert uartscope_theme.TEXT["inverse"] == "#ffffff"
    assert uartscope_theme.RADIUS["sm"] == "4px"
    assert uartscope_theme.RADIUS["md"] == "6px"
    assert uartscope_theme.RADIUS["lg"] == "8px"
    assert max(uartscope_theme.TYPE["weight"].values()) <= 600
    assert "Geist Mono" in uartscope_theme.TYPE["mono"]

    css = uartscope_theme.build_css()
    for expected in (
        "--us-status-error:",
        "--us-status-warn:",
        ".us-status-error",
        ".us-status-warn",
        ".us-text-muted",
        'font-feature-settings: "cv01", "ss03"',
        "font-variant-ligatures:none",
        "font-variant-numeric:tabular-nums",
        "text-transform:none",
    ):
        assert expected in css, f"missing {expected!r} in build_css()"


def test_perturbing_token_causes_audit_failure(tmp_path: Path) -> None:
    """Mutating a live token without updating CONTRAST_EXPECTED fails --audit."""
    src = (REPO_ROOT / "uartscope_theme.py").read_text(encoding="utf-8")
    perturbed = src.replace('"base": "#08090a"', '"base": "#141413"', 1)
    assert perturbed != src
    tmp_mod = tmp_path / "uartscope_theme.py"
    tmp_mod.write_text(perturbed, encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "-m", "uartscope_theme", "--audit"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "DRIFT" in proc.stdout
    assert "FAIL:" in proc.stdout
