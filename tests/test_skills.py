"""Skill schemas and tool discovery are validated against canonical files."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import validate_skills

DISCOVERY_DIRS = (".agents/skills", ".claude/skills")


def _skill(root, name="task-alpha", *, nested=False, frontmatter=None):
    directory = root / "docs/developer-guide/harness"
    if nested:
        directory /= "skills"
    directory /= name
    directory.mkdir(parents=True, exist_ok=True)
    frontmatter = frontmatter or f"name: {name}\ndescription: A project skill."
    (directory / "SKILL.md").write_text(
        f"---\n{frontmatter}\n---\n\nInstructions.\n",
        encoding="utf-8",
    )
    return directory


def _link(root, skill, *, name=None):
    for relative in DISCOVERY_DIRS:
        directory = root / relative
        directory.mkdir(parents=True, exist_ok=True)
        (directory / (name or skill.name)).symlink_to(os.path.relpath(skill, directory), target_is_directory=True)


@pytest.fixture
def skill_repo(tmp_path):
    first = _skill(tmp_path)
    second = _skill(tmp_path, "task-beta", nested=True)
    for skill in (first, second):
        _link(tmp_path, skill)
    return tmp_path, first, second


def test_default_inventory_uses_both_layouts_and_ignores_other_installed_skills(skill_repo, capsys):
    root, _, _ = skill_repo
    # Frozen examples must not become canonical skills or require discovery links.
    frozen = root / "docs/developer-guide/harness/meta-skills/example/skills/foreign-skill"
    frozen.mkdir(parents=True)
    (frozen / "SKILL.md").write_text("not a valid project manifest", encoding="utf-8")
    for relative in DISCOVERY_DIRS:
        unrelated = root / relative / "personal-helper"
        unrelated.mkdir()
        (unrelated / "SKILL.md").write_text("outside project validation", encoding="utf-8")
        (root / relative / "frozen-example").symlink_to(os.path.relpath(frozen, unrelated.parent))
        (root / relative / "unrelated-dangling").symlink_to("../../outside-project")
    assert validate_skills.main(["validate_skills.py"], root=root) == 0
    output = capsys.readouterr().out
    assert "task-alpha" in output and "task-beta" in output
    assert "foreign-skill" not in output
    added = _skill(root, "task-new")
    _link(root, added)
    assert validate_skills.main(["validate_skills.py"], root=root) == 0
    assert "task-new" in capsys.readouterr().out


@pytest.mark.parametrize("discovery", DISCOVERY_DIRS)
@pytest.mark.parametrize(
    "fault,diagnostic",
    [
        ("missing", "missing symlink"),
        ("dangling", "dangling or unresolvable"),
        ("absolute", "absolute symlink"),
        ("wrong-target", "wrong target"),
        ("manifest-target", "wrong target"),
        ("directory-copy", "not a file or directory copy"),
        ("file-copy", "not a file or directory copy"),
        ("loop", "dangling or unresolvable"),
    ],
)
def test_discovery_faults_fail_with_the_affected_entry(skill_repo, capsys, discovery, fault, diagnostic):
    root, first, second = skill_repo
    link = root / discovery / first.name
    link.unlink()
    if fault == "dangling":
        link.symlink_to("../../missing-skill")
    elif fault == "absolute":
        link.symlink_to(first)
    elif fault == "wrong-target":
        link.symlink_to(os.path.relpath(second, link.parent))
    elif fault == "manifest-target":
        link.symlink_to(os.path.relpath(first / "SKILL.md", link.parent))
    elif fault == "directory-copy":
        shutil.copytree(first, link)
    elif fault == "file-copy":
        shutil.copyfile(first / "SKILL.md", link)
    elif fault == "loop":
        link.symlink_to(link.name)
    assert validate_skills.main(["validate_skills.py"], root=root) == 1
    output = capsys.readouterr().out
    assert str(link) in output
    assert diagnostic in output


@pytest.mark.parametrize("discovery", DISCOVERY_DIRS)
def test_discovery_link_must_point_directly_to_canonical_directory(skill_repo, capsys, discovery):
    root, first, _ = skill_repo
    other = next(directory for directory in DISCOVERY_DIRS if directory != discovery)
    link = root / discovery / first.name
    link.unlink()
    link.symlink_to(os.path.relpath(root / other / first.name, link.parent))
    assert link.resolve() == first.resolve()
    assert validate_skills.main(["validate_skills.py"], root=root) == 1
    output = capsys.readouterr().out
    assert str(link) in output and "indirect link" in output
    assert str(first) in output


def test_duplicate_names_are_reported_before_inventory_overwrite(skill_repo, capsys):
    root, first, _ = skill_repo
    duplicate = _skill(root, first.name, nested=True)
    assert validate_skills.main(["validate_skills.py"], root=root) == 1
    output = capsys.readouterr().out
    assert "Duplicate skill name" in output
    assert str(first) in output and str(duplicate) in output


@pytest.mark.parametrize("discovery", DISCOVERY_DIRS)
@pytest.mark.parametrize("kind", ["old-name", "removed-direct", "removed-nested", "prefixed-link", "prefixed-copy"])
def test_stale_and_orphan_project_entries_fail(skill_repo, capsys, discovery, kind):
    root, first, _ = skill_repo
    name = "omnitrade-removed" if kind.startswith("prefixed") else "old-tool-name"
    entry = root / discovery / name
    if kind == "prefixed-copy":
        entry.mkdir()
    else:
        targets = {
            "old-name": first,
            "removed-direct": first.parent / "old-removed-skill",
            "removed-nested": first.parent / "skills/old-removed-skill",
            "prefixed-link": root / "outside-project",
        }
        entry.symlink_to(os.path.relpath(targets[kind], entry.parent))
    assert validate_skills.main(["validate_skills.py"], root=root) == 1
    output = capsys.readouterr().out
    assert str(entry) in output and "stale or orphan" in output


@pytest.mark.parametrize(
    "manifest,diagnostic",
    [
        ("name: [unfinished", "invalid YAML"),
        ("- not-a-mapping", "must be a YAML mapping"),
        ("name: [not, a, string]\ndescription: Example", "'name' must be a string"),
        ("name: null\ndescription: Example", "'name' must be a string"),
        ("name: task-alpha\ndescription: null", "'description' must be a string"),
        ("name: task-alpha\ndescription: Example\n1: value\nextra: value", "Unexpected key"),
    ],
)
def test_malformed_inventory_manifest_reports_failure_without_crashing(tmp_path, capsys, manifest, diagnostic):
    _skill(tmp_path, frontmatter=manifest)
    assert validate_skills.main(["validate_skills.py"], root=tmp_path) == 1
    assert diagnostic in capsys.readouterr().out


def test_non_utf8_manifest_reports_read_failure(tmp_path, capsys):
    skill = _skill(tmp_path)
    (skill / "SKILL.md").write_bytes(b"\xff\xfe")
    assert validate_skills.main(["validate_skills.py"], root=tmp_path) == 1
    assert "cannot read manifest" in capsys.readouterr().out


@pytest.mark.parametrize(
    "manifest,diagnostic",
    [
        ("name: task-alpha", "Missing required key"),
        ("name: other-name\ndescription: Example", "but the directory"),
        ("name: task-alpha\ndescription: Example\nstatus: current", "Unexpected key"),
        ("name: task-alpha\ndescription: Example <tag>", "angle brackets"),
        ("name: task-alpha\ndescription: Example\ncompatibility: " + "x" * 501, "exceeds 500"),
    ],
)
def test_explicit_directories_retain_schema_checks(tmp_path, capsys, manifest, diagnostic):
    skill = _skill(tmp_path, frontmatter=manifest)
    assert validate_skills.main(["validate_skills.py", str(skill)], root=tmp_path) == 1
    output = capsys.readouterr().out
    assert diagnostic in output
    assert "missing symlink" not in output


def test_explicit_directory_cli_succeeds_without_repository_links_from_another_cwd(tmp_path):
    skill = _skill(tmp_path)
    result = subprocess.run(
        [sys.executable, str(Path(validate_skills.__file__).resolve()), str(skill)],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert skill.name in result.stdout


def test_default_cli_uses_script_repository_and_fails_for_missing_links(skill_repo):
    root, first, _ = skill_repo
    script = root / "scripts/validate_skills.py"
    script.parent.mkdir()
    shutil.copyfile(validate_skills.__file__, script)
    (root / DISCOVERY_DIRS[0] / first.name).unlink()
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=root.parent,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1
    assert "missing symlink" in result.stdout
    assert "Traceback" not in result.stderr


def test_empty_repository_fails(tmp_path, capsys):
    assert validate_skills.main(["validate_skills.py"], root=tmp_path) == 1
    assert "No skills found" in capsys.readouterr().err
