#!/usr/bin/env python3
"""Validate canonical Harness skills and their project discovery links.

Project skills use a closed frontmatter schema — `name`,
`description`, `license`, `allowed-tools`, `metadata`, `compatibility`, and
nothing else. This gate rejects extra top-level keys and checks discovery
links separately; client acceptance verifies actual loading and invocation.

The five doc-metadata fields (`status` / `authority` / `owner` / `updated` /
`applies_to`) therefore go under `metadata:`, whose contents are not validated.
`harness/meta-skills/4-fixed-procedure` §6 and `5-flexible-procedure` §6 both
document this; this script is the executable form of that rule.

Usage:
    python3 scripts/validate_skills.py            # canonical schemas + discovery links
    python3 scripts/validate_skills.py <dir>...   # standalone schema validation

Exit code is 0 when every skill validates, 1 otherwise.
"""

from __future__ import annotations

import os
import re
import sys
from contextlib import suppress
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    sys.exit("PyYAML is required: uv run python scripts/validate_skills.py")

ALLOWED_PROPERTIES = {"name", "description", "license", "allowed-tools", "metadata", "compatibility"}
REQUIRED_PROPERTIES = {"name", "description"}
NAME_RE = re.compile(r"^[a-z0-9-]+$")
MAX_NAME_LEN = 64
MAX_DESCRIPTION_LEN = 1024
MAX_COMPATIBILITY_LEN = 500

# Only the harness's own skills. `meta-skills/` is the frozen template library:
# its example skills belong to the project they were authored in and are not
# ours to lint. Both layouts occur — process skills sit under `skills/<name>/`,
# companion skills at `harness/<name>/`.
SKILL_GLOBS = (
    "docs/developer-guide/harness/*/SKILL.md",
    "docs/developer-guide/harness/skills/*/SKILL.md",
)
DISCOVERY_DIRS = (".agents/skills", ".claude/skills")


def _read_frontmatter(skill_dir: Path) -> tuple[dict | None, list[str]]:
    """Read malformed manifests as diagnostics, including during inventory discovery."""
    skill_md = skill_dir / "SKILL.md"
    try:
        content = skill_md.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return None, [f"{skill_md}: cannot read manifest: {exc}"]
    if not content.startswith("---"):
        return None, [f"{skill_md}: no YAML frontmatter found"]

    match = re.match(r"^---\n(.*?)\n---", content, re.DOTALL)
    if not match:
        return None, [f"{skill_md}: invalid frontmatter format"]

    try:
        frontmatter = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        return None, [f"{skill_md}: invalid YAML: {exc}"]
    if not isinstance(frontmatter, dict):
        return None, [f"{skill_md}: frontmatter must be a YAML mapping"]
    return frontmatter, []


def _validate_frontmatter(skill_dir: Path, frontmatter: dict) -> list[str]:
    problems: list[str] = []

    unexpected = set(frontmatter) - ALLOWED_PROPERTIES
    if unexpected:
        problems.append(
            f"Unexpected key(s) in SKILL.md frontmatter: {', '.join(sorted(map(str, unexpected)))}. "
            f"Allowed properties are: {', '.join(sorted(ALLOWED_PROPERTIES))}"
        )

    missing = REQUIRED_PROPERTIES - set(frontmatter)
    if missing:
        problems.append(f"Missing required key(s): {', '.join(sorted(missing))}")

    name = frontmatter.get("name")
    if "name" in frontmatter:
        if not isinstance(name, str):
            problems.append("'name' must be a string")
        elif not NAME_RE.fullmatch(name) or name.startswith("-") or name.endswith("-") or "--" in name:
            problems.append(f"'name' must be kebab-case: {name!r}")
        elif len(name) > MAX_NAME_LEN:
            problems.append(f"'name' exceeds {MAX_NAME_LEN} characters")

    description = frontmatter.get("description")
    if "description" in frontmatter:
        if not isinstance(description, str):
            problems.append("'description' must be a string")
        elif "<" in description or ">" in description:
            problems.append("'description' must not contain angle brackets")
        elif len(description) > MAX_DESCRIPTION_LEN:
            problems.append(f"'description' exceeds {MAX_DESCRIPTION_LEN} characters")

    compatibility = frontmatter.get("compatibility")
    if compatibility is not None:
        if not isinstance(compatibility, str):
            problems.append("'compatibility' must be a string")
        elif len(compatibility) > MAX_COMPATIBILITY_LEN:
            problems.append(f"'compatibility' exceeds {MAX_COMPATIBILITY_LEN} characters")

    # The skill directory name is how a project skill is discovered; a mismatch
    # means `/name` and the description-triggered name disagree.
    if isinstance(name, str) and name != skill_dir.name:
        problems.append(f"'name' is {name!r} but the directory is {skill_dir.name!r}")

    return problems


def validate(skill_dir: Path) -> list[str]:
    """Validate one skill's schema without requiring repository discovery links."""
    frontmatter, problems = _read_frontmatter(skill_dir)
    return problems if frontmatter is None else _validate_frontmatter(skill_dir, frontmatter)


def _managed_target(path: Path, root: Path) -> bool:
    """Identify canonical-layout targets, including removed or renamed skill paths."""
    try:
        parts = path.relative_to(root / "docs/developer-guide/harness").parts
    except ValueError:
        return False
    if not parts or parts[0] in {"meta-skills", "drift-ledger"}:
        return False
    return len(parts) >= 2 if parts[0] == "skills" else True


def validate_discovery(root: Path, inventory: dict[str, Path]) -> list[str]:
    """Check both tool entry points against the discovered canonical inventory."""
    problems = []
    for relative_dir in DISCOVERY_DIRS:
        directory = root / relative_dir
        for name, canonical in inventory.items():
            link = directory / name
            expected = f"expected canonical directory {canonical}"
            if not link.is_symlink():
                problem = (
                    "must be a relative symlink, not a file or directory copy" if link.exists() else "missing symlink"
                )
                problems.append(f"{link}: {problem}; {expected}")
                continue
            target = link.readlink()
            if target.is_absolute():
                problems.append(f"{link}: absolute symlink target is not allowed: {target}; {expected}")
                continue
            try:
                resolved = link.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                problems.append(f"{link}: dangling or unresolvable symlink: {exc}; {expected}")
                continue
            lexical = Path(os.path.abspath(link.parent / target))
            if lexical != canonical.absolute() or resolved != canonical.resolve():
                problems.append(f"{link}: wrong target or indirect link {target}; {expected}")

        if not directory.is_dir():
            continue
        for entry in sorted(directory.iterdir()):
            if entry.name in inventory:
                continue
            managed = entry.name.startswith("omnitrade-")
            if entry.is_symlink():
                target = entry.readlink()
                lexical = Path(os.path.abspath(entry.parent / target))
                managed |= _managed_target(lexical, root)
                with suppress(OSError, RuntimeError):
                    managed |= _managed_target(entry.resolve(), root)
            if managed:
                problems.append(f"{entry}: stale or orphan project skill entry; no matching canonical skill")
    return problems


def main(argv: list[str], *, root: Path | None = None) -> int:
    root = (root or Path(__file__).resolve().parent.parent).resolve()
    if len(argv) > 1:
        targets = [Path(a) for a in argv[1:]]
    else:
        targets = sorted({p.parent for g in SKILL_GLOBS for p in root.glob(g)})

    if not targets:
        print("No skills found.", file=sys.stderr)
        return 1

    failures = 0
    inventory = {}
    for skill_dir in targets:
        frontmatter, problems = _read_frontmatter(skill_dir)
        if frontmatter is not None:
            problems.extend(_validate_frontmatter(skill_dir, frontmatter))
            name = frontmatter.get("name")
            if len(argv) == 1 and isinstance(name, str) and NAME_RE.fullmatch(name):
                if name in inventory:
                    problems.append(f"Duplicate skill name {name!r}: {inventory[name]} and {skill_dir}")
                else:
                    inventory[name] = skill_dir
        if problems:
            failures += 1
            print(f"✗ {skill_dir.name}")
            for problem in problems:
                print(f"    {problem}")
        else:
            print(f"✓ {skill_dir.name}")

    discovery_problems = validate_discovery(root, inventory) if len(argv) == 1 else []
    for problem in discovery_problems:
        print(f"✗ {problem}")

    print()
    if failures or discovery_problems:
        print(
            f"✗ {failures}/{len(targets)} skill(s) failed schema validation; {len(discovery_problems)} discovery error(s)"
        )
        return 1
    print(f"✓ 全部通过：{len(targets)} 个 skill")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
