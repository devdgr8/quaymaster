"""The documentation makes promises, too. Here is what can be checked about them."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import report
import yaml

from quaymaster.infra.workload import WISHES
from quaymaster.policy import Policy
from quaymaster.server.production import Settings

ROOT = Path(__file__).resolve().parents[1]
PAGES = [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]


def prose(page: Path) -> str:
    """A page without its code blocks."""
    return re.sub(r"^```.*?^```", "", page.read_text(), flags=re.DOTALL | re.MULTILINE)


def anchors(page: Path) -> set[str]:
    """The names that GitHub gives to headings."""
    found = re.findall(r"^#+ (.+)$", prose(page), re.MULTILINE)
    plain = [re.sub(r"\[([^]]*)]\([^)]*\)|`", r"\1", h).strip().lower() for h in found]
    return {re.sub(r"[^\w\- ]", "", h).replace(" ", "-") for h in plain}


@pytest.mark.parametrize("page", PAGES, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_link_leads_somewhere(page: Path) -> None:
    for target in re.findall(r"""(?:]\(|(?:src|srcset|href)=")([^)"\s]+)""", prose(page)):
        if target.startswith(("http://", "https://")):
            continue
        path, _, anchor = target.partition("#")
        goal = (page.parent / path).resolve() if path else page
        assert goal.exists(), target
        assert not anchor or goal.suffix != ".md" or anchor in anchors(goal), target


@pytest.mark.parametrize("page", PAGES, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_proof_that_is_named_exists(page: Path) -> None:
    code = "\n".join(p.read_text() for p in (ROOT / "tests").glob("*.py"))
    files = {p.name for p in (ROOT / "tests").glob("*.py")}
    for name in re.findall(r"`(?:tests/)?(test_\w+(?:\.py)?)…?`", prose(page)):
        assert name in files or f"def {name}" in code, name
    drills = set(re.findall(r'^    "([a-z-]+)": \w+,$', (ROOT / "e2e/drill.py").read_text(), re.MULTILINE))
    for name in re.findall(r"[Dd]rills? `([a-z-]+)`", prose(page)):
        assert name in drills, name


@pytest.mark.parametrize("page", report.PAGES, ids=lambda p: str(p.relative_to(ROOT)))
def test_the_numbers_are_the_measured_ones(page: Path) -> None:
    text = page.read_text()
    assert report.filled(text) == text, "run bench/report.py"


@pytest.mark.parametrize("page", PAGES, ids=lambda p: str(p.relative_to(ROOT)))
def test_nothing_is_left_to_be_filled_in(page: Path) -> None:
    assert not re.search(r"\{\{\w+}}|TODO|TBD", page.read_text())


def test_everything_that_owners_can_say_is_explained() -> None:
    guide = (ROOT / "docs/OPERATIONS.md").read_text()
    missing = [name for name in WISHES if f"`{name}`" not in guide]
    assert not missing


def test_every_setting_is_shown_in_the_example_files() -> None:
    for model, file in ((Policy, "policy.yaml"), (Settings, "quaymaster.yaml")):
        text = (ROOT / "config" / file).read_text()
        missing = [k for k in model.model_fields if not re.search(rf"^(?:# )?{k}:", text, re.MULTILINE)]
        assert not missing, file
        assert yaml.safe_load(text)
