"""
Guards on the shipped SKILL.md files themselves.

The skills are prose the model follows verbatim, so a stale command in one is a
user-visible bug that no amount of Python coverage reaches: the model reads
`python setup.py` out of the file and tells the user to run it.
"""
import inspect
import re
from pathlib import Path

import pytest

from loci import api, mcp_server, skill_assembly
from loci.tools.relation_registry import REFERENCES_DIR, RelationRegistry

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / "src" / "loci" / "skills"

# SKILL.md and its translations (SKILL.ru-RU.md, ...). The model follows a
# translation verbatim just as it follows the English file, so every guard
# below applies to both.
SKILL_FILES = sorted(SKILLS_DIR.glob("*/SKILL*.md"))

# Invocations that no longer exist after the package move. The value is what to
# use instead, so a failure says what to write rather than only what is wrong.
REMOVED_COMMANDS = {
    "python setup.py": "uv run setup.py",
    "python tools/vault_init.py": "the set_vault_root tool (see NOT_CONFIGURED_MESSAGE)",
    "loci_mcp/server.py": "loci-mcp",
    "server/http_server.py": "loci.http_server",
    "loci-skill/": "src/loci/skills/",
}

# Where a stale command is a bug: prose and code a user or the model acts on.
# The skills are the sharp end, but the same commands were left behind in the
# README, the design copy spec, and setup.py's own usage line, none of which the
# skills glob reaches.
SEARCHED_SUFFIXES = {".md", ".py"}
SEARCHED_ROOTS = [
    REPO_ROOT / "src",
    REPO_ROOT / "docs",
    REPO_ROOT / "app" / "design",
    REPO_ROOT / "tests",
]
SEARCHED_TOP_LEVEL_FILES = [
    REPO_ROOT / "README.md",
    REPO_ROOT / "CLAUDE.md",
    REPO_ROOT / "setup.py",
]

# This file has to name the removed commands to test for them.
EXEMPT = {Path(__file__).resolve()}


def _searched_files() -> list[Path]:
    found = [p for p in SEARCHED_TOP_LEVEL_FILES if p.exists()]
    for root in SEARCHED_ROOTS:
        if not root.is_dir():
            continue
        found += [
            p for p in root.rglob("*")
            if p.is_file() and p.suffix in SEARCHED_SUFFIXES
            and "node_modules" not in p.parts
        ]
    return sorted(set(found) - EXEMPT)


SEARCHED_FILES = _searched_files()


def _frontmatter(text: str) -> str:
    """
    The frontmatter block only, so a `skill_version:` shown as an example inside
    the body is not mistaken for the file's own declaration.
    """
    if not text.startswith("---"):
        return ""
    return text.split("\n---", 1)[0]


def test_there_are_skill_files_to_check():
    """A bad glob would make every test below vacuously pass."""
    assert SKILL_FILES, f"no SKILL.md found under {SKILLS_DIR}"


@pytest.mark.parametrize("skill", SKILL_FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_skill_carries_no_version_check(skill):
    """
    The version check was how a local copy decided whether to defer to the
    server: whenever the numbers matched it ran on its own, and anything the
    server composed — the user's overlay — was never seen. The local copy is
    a stub now (skills_install.py) and the server serves every procedure
    live, so a version has nothing to compare against and a check would only
    invite the model to skip the assembled document it was already given.
    """
    text = skill.read_text(encoding="utf-8")
    assert "skill_version" not in text, f"{skill.parent.name} still declares a skill_version"
    assert "Version Check" not in text, f"{skill.parent.name} still carries a version check"


@pytest.mark.parametrize("skill", SKILL_FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_skill_frontmatter_is_only_what_the_stub_needs(skill):
    """
    The stub copies the frontmatter verbatim, so it is the one part of a
    skill that reaches ~/.claude/skills/ — and a key added here ships to every
    install and stays until the next `loci skills`. Keep it to what Claude
    Code reads to trigger the skill.
    """
    frontmatter, _ = skill_assembly.split_frontmatter(skill.read_text(encoding="utf-8"))
    assert frontmatter, f"{skill.parent.name} has no frontmatter — Claude Code needs name and description"
    keys = re.findall(r"^([a-z_]+):", frontmatter, re.MULTILINE)
    assert keys == ["name", "description"], f"{skill.parent.name} frontmatter keys: {keys}"
    assert f"name: {skill.parent.name}\n" in frontmatter


@pytest.mark.parametrize("skill", SKILL_FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_skill_protects_at_least_one_section(skill):
    """
    The overlay contract is "the user's additions win, except under 🔒 and where
    behavior.yaml says otherwise" — see `_preamble` in skill_assembly.py for the
    exact wording. A procedure with no 🔒 heading has handed the user every rule it has —
    including "ask before writing" — which is not what the marker is for.
    """
    text = skill.read_text(encoding="utf-8")
    protected = [
        line for line in text.splitlines()
        if line.startswith("#") and skill_assembly.PROTECTED in line
    ]
    assert protected, f"{skill.parent.name} marks no heading with {skill_assembly.PROTECTED}"


@pytest.mark.parametrize("skill", SKILL_FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_skill_has_an_overlay_seed(skill):
    """
    Every packaged skill needs its `<name>-user.md` in references/ — that is
    what vault_init seeds, and what read_skill falls back to for a vault seeded
    before the overlay existed. A skill without one reads as having no
    additions at all, silently.
    """
    from loci.tools.vault_init import USER_SKILL_OVERLAYS

    slug = skill.parent.name
    name = skill_assembly.seed_filename(slug)
    assert (SKILLS_DIR / "references" / name).is_file(), f"missing references/{name}"
    assert slug in USER_SKILL_OVERLAYS, (
        f"{slug} is not seeded — add it to USER_SKILL_OVERLAYS"
    )


@pytest.mark.parametrize("skill", SKILL_FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_no_skill_names_a_command_that_was_removed(skill):
    """
    These paths went away when Loci became an installable package. A skill that
    still names one hands the user a command that fails.
    """
    text = skill.read_text(encoding="utf-8")
    for removed, replacement in REMOVED_COMMANDS.items():
        assert removed not in text, (
            f"{skill.parent.name} still names `{removed}` — use `{replacement}`"
        )


# `read_skill` defaults to this skill, and the stub always passes the name
# explicitly — the default only matters when a caller drops the argument.
READ_SKILL_DEFAULT = "loci-save"


def test_read_skill_default_names_a_skill_that_exists():
    """
    Renaming the loci-save directory satisfies every other guard while leaving
    the code default pointing at a path that is gone, so `loci__read_skill`
    with no argument raises FileNotFoundError with the suite still green.
    """
    assert (SKILLS_DIR / READ_SKILL_DEFAULT / "SKILL.md").exists(), (
        f"read_skill defaults to {READ_SKILL_DEFAULT!r}, but "
        f"src/loci/skills/{READ_SKILL_DEFAULT}/SKILL.md does not exist — "
        "point the default at a skill that ships"
    )


@pytest.mark.parametrize(
    "func", [api.read_skill, mcp_server.read_skill], ids=["api", "mcp_server"]
)
def test_read_skill_default_is_a_skill_that_ships(func):
    param = inspect.signature(func).parameters.get("skill")
    default = param.default if param else "<no `skill` parameter>"
    assert default == READ_SKILL_DEFAULT, (
        f"{func.__module__}.read_skill now defaults to {default!r}; "
        "keep it in step with READ_SKILL_DEFAULT above"
    )


def test_the_removed_command_search_covers_something():
    """A bad root list would make the repo-wide guard vacuously pass."""
    assert len(SEARCHED_FILES) > 20, f"only {len(SEARCHED_FILES)} files searched"
    assert (REPO_ROOT / "README.md") in SEARCHED_FILES
    # Naming the roots that carry prose, so dropping one fails here rather than
    # leaving the guard quietly green over a directory it no longer reads.
    for root in (REPO_ROOT / "src", REPO_ROOT / "docs", REPO_ROOT / "tests",
                 REPO_ROOT / "app" / "design"):
        assert any(root in p.parents for p in SEARCHED_FILES), f"nothing searched under {root}"


@pytest.mark.parametrize(
    "path", SEARCHED_FILES, ids=lambda p: str(p.relative_to(REPO_ROOT))
)
def test_no_prose_or_script_names_a_command_that_was_removed(path):
    """
    Wider than the skills glob on purpose. `python setup.py` outlived the
    package move in setup.py's own usage line and in the UI error-copy spec,
    where the skills test could not see it — and copy in a spec is what the next
    error message gets written from.
    """
    text = path.read_text(encoding="utf-8", errors="ignore")
    for removed, replacement in REMOVED_COMMANDS.items():
        assert removed not in text, (
            f"{path.relative_to(REPO_ROOT)} still names `{removed}` — "
            f"use `{replacement}`"
        )


# ---------------------------------------------------------------------------
# Size and tool-surface guards
# ---------------------------------------------------------------------------

# A skill is a procedure the model has to hold in its head for a whole
# interaction. loci-save reached 790 lines and the model skimmed it — a real
# save on 2026-09-10 skipped the link-scan step and wrote a meeting note
# without checking for the entity it named. Knowledge belongs in reference
# files read on demand (`read_meta`), deterministic steps belong in tools;
# only the procedure belongs here. Raise this number deliberately, not to
# make a failure go away.
MAX_SKILL_LINES = 305

TOOL_CALL = re.compile(r"`loci__([a-z_]+)")
META_READ = re.compile(r'loci__read_meta\(file="([a-z-]+)"\)')

# A backtick token that is lowercase and hyphenated: the canonical shape of a
# multi-word relation name (define_relation requires lowercase-hyphenated
# names), which is also where a made-up name like `child-of` hides.
BACKTICKED_KEBAB = re.compile(r"`([a-z][a-z0-9]*(?:-[a-z0-9]+)+)`")

# Hyphenated backtick tokens in the skills that are NOT relation names — other
# vocabulary the skills legitimately name in backticks. Each entry is recorded
# with its home so a future author decides deliberately: a new hyphenated
# non-relation token goes here, never into the relation dictionary just to
# satisfy the guard.
NON_RELATION_KEBAB_TOKENS = {
    # read_meta keys (api.read_meta file_map)
    "field-dictionary",
    "has-asset-guide",
    "relation-dictionary",
    "relation-dictionary-user",
    # document subtypes (ontology.yaml)
    "blog-post",
    "meeting-notes",
    # lint codes (vault_linter)
    "conflicted-copy",
    "duplicate-uid",
    # domain values (write_vault `domains`)
    "technology-engineering",
}

# A skill's own slug (`loci-daily`, `loci-save`, ...) is prose, not a relation.
SKILL_SLUGS = {p.parent.name for p in SKILL_FILES}


@pytest.mark.parametrize("skill", SKILL_FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_skill_stays_short_enough_to_be_followed(skill):
    lines = len(skill.read_text(encoding="utf-8").splitlines())
    assert lines <= MAX_SKILL_LINES, (
        f"{skill.parent.name}/{skill.name} is {lines} lines (cap {MAX_SKILL_LINES}). "
        "Move knowledge into a reference file served by read_meta, or a "
        "deterministic step into a tool, rather than raising the cap."
    )


def _registered_tool_names() -> set[str]:
    return {t.name for t in mcp_server.mcp._tool_manager.list_tools()}


def _registered_relation_names() -> set[str]:
    """Relation names the server will accept: canonical + user additions."""
    registry = RelationRegistry.load(
        REFERENCES_DIR / "relation-dictionary.yaml",
        REFERENCES_DIR / "relation-dictionary-user.yaml",
    )
    return registry.relation_names()


@pytest.mark.parametrize("skill", SKILL_FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_every_tool_a_skill_names_is_registered(skill):
    """
    The skill ↔ tool sync rule, enforced: a skill that names a tool the server
    does not register sends the model to a call that fails.
    """
    named = set(TOOL_CALL.findall(skill.read_text(encoding="utf-8")))
    unknown = sorted(named - _registered_tool_names())
    assert not unknown, f"{skill.parent.name} names tools that do not exist: {unknown}"


@pytest.mark.parametrize("skill", SKILL_FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_every_meta_key_a_skill_reads_exists(skill, tmp_vault):
    """
    The other half of the sync rule: every `read_meta(file=...)` a skill
    spells out has to be a key api.read_meta answers — the reference files
    lifted out of loci-save are only reachable through it.
    """
    keys = set(META_READ.findall(skill.read_text(encoding="utf-8")))
    if not keys:
        pytest.skip("reads no meta file")
    for key in sorted(keys):
        assert api.read_meta(key).strip(), f"{skill.parent.name} reads unknown meta key {key!r}"


@pytest.mark.parametrize("skill", SKILL_FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_every_relation_a_skill_names_is_registered(skill):
    """
    A skill that tells the model to add a relation that is not in the relation
    registry sends the model to a write the server rejects. This bit loci-save:
    it told the model to add `child-of` for a topic's parent, but `child-of` is
    not a registered relation — a child topic links to its parent with
    `belongs-to`.

    Relation names are lowercase-hyphenated, so the guard scans every backtick
    token that contains a hyphen and asserts it is a registered relation (or
    another known hyphenated vocabulary word, or the skill's own slug).
    Single-word relation names (`about`, `uses`) are indistinguishable from
    ordinary prose in a deterministic check and are not scanned — the hyphenated
    form is the multi-word shape where a made-up name hides.
    """
    named = set(BACKTICKED_KEBAB.findall(skill.read_text(encoding="utf-8")))
    registered = _registered_relation_names()
    unknown = sorted(named - registered - SKILL_SLUGS - NON_RELATION_KEBAB_TOKENS)
    assert not unknown, (
        f"{skill.parent.name} names {unknown}, which is not a registered "
        "relation — use an existing relation, register the name in "
        "relation-dictionary.yaml, or (if it is other vocabulary) add it to "
        "NON_RELATION_KEBAB_TOKENS"
    )


FIELD_DICTIONARY = SKILLS_DIR / "references" / "field-dictionary.md"

# The `relations` field's description ends in a parenthetical of example relation
# verbs. `authored-by` slipped into that list once and was not a registered
# relation, sending the model to a write the server rejects.
RELATION_EXAMPLE_LIST = re.compile(r"where type is a relation verb \(e\.g\. ([^)]+)\)")


def test_field_dictionary_names_only_registered_relations_in_the_example_list():
    """
    The skill scan above reaches SKILL.md files, but `relations` is documented in
    field-dictionary.md, which no skill glob covers. Its example list is the one
    place the reference enumerates relation verbs, and an unregistered name there
    is the same bug as a stale skill. Scope to that list rather than scanning the
    whole file: the surrounding prose names domain values, subtypes and genre
    slugs that are not relations and would drown the signal in false positives.
    """
    text = FIELD_DICTIONARY.read_text(encoding="utf-8")
    match = RELATION_EXAMPLE_LIST.search(text)
    assert match, (
        "field-dictionary.md no longer spells the relation-verb example list — "
        "restore it or drop this guard"
    )
    tokens = {token.strip() for token in match.group(1).split(",") if token.strip()}
    unknown = sorted(tokens - _registered_relation_names())
    assert not unknown, (
        f"field-dictionary.md names {unknown} as example relation verbs, which "
        "are not registered — use an existing relation or register the name in "
        "relation-dictionary.yaml"
    )


@pytest.mark.parametrize(
    "skill_file, step2_heading, step3_heading, only_when_needed",
    [
        (
            SKILLS_DIR / "loci-save" / "SKILL.md",
            "### Step 2 — Generate frontmatter",
            "### Step 3 — Resolve mentions and link",
            "only when needed",
        ),
        (
            SKILLS_DIR / "loci-save" / "SKILL.ru-RU.md",
            "### Шаг 2 — Соберите frontmatter",
            "### Шаг 3 — Найдите упоминания и свяжите их",
            "только по необходимости",
        ),
    ],
    ids=["en", "ru-RU"],
)
def test_loci_save_step_2_requires_tag_dictionary_read(
    skill_file, step2_heading, step3_heading, only_when_needed
):
    """
    Step 2 must make the tag-dictionary read mandatory — in the "Always" group
    beside the ontology read — not a conditional "read only when needed". A
    conditional read is how a save skipped the vocabulary and minted synonym
    tags (or duplicate topics) that already existed. The same step must list
    existing topics before proposing a new one.
    """
    text = skill_file.read_text(encoding="utf-8")
    step2 = text.split(step2_heading, 1)[1].split(step3_heading, 1)[0]
    always, marker, conditional = step2.partition(only_when_needed)
    assert marker, (
        f"Step 2 has no {only_when_needed!r} marker — expected a conditional list "
        "to follow the mandatory reads"
    )
    assert 'loci__read_meta(file="ontology")' in always
    assert 'loci__read_meta(file="tag-dictionary")' in always
    assert 'loci__find_nodes(type="topic")' in always
    # Mandatory now means the tag-dictionary is no longer in the conditional list.
    assert "tag-dictionary" not in conditional, "tag-dictionary is still listed as conditional"


def test_save_skill_has_the_agent_read_a_file_before_saving_it():
    """save_asset writes a title-only body, so the summary is what a search can match."""
    skills = Path(__file__).parent.parent / "src" / "loci" / "skills"
    for name, needle in (("loci-save/SKILL.md", "**Read the file before saving it.**"),
                         ("loci-save/SKILL.ru-RU.md", "**Прочитайте файл перед сохранением.**"),
                         ("loci-ingest-directory/SKILL.md", "read the file and write one sentence"),
                         ("loci-ingest-directory/SKILL.ru-RU.md", "прочитайте файл и напишите"),
                         ("loci-inbox/SKILL.md", "saves notes without a summary"),
                         ("loci-inbox/SKILL.ru-RU.md", "сохраняет заметки без summary")):
        assert needle in (skills / name).read_text(encoding="utf-8"), name
    for name, needle in (("loci-save/SKILL.md", "without passwords, keys or contact details"),
                         ("loci-save/SKILL.ru-RU.md", "без паролей, ключей и контактных данных"),
                         ("loci-ingest-directory/SKILL.md", "real passwords or keys"),
                         ("loci-ingest-directory/SKILL.ru-RU.md", "настоящие пароли или ключи"),
                         ("loci-inbox/SKILL.md", "loci__resolve_asset(uid)"),
                         ("loci-inbox/SKILL.ru-RU.md", "loci__resolve_asset(uid)")):
        assert needle in (skills / name).read_text(encoding="utf-8"), name
    for name, needle in (("loci-save/SKILL.md", "holding real passwords or keys"),
                         ("loci-save/SKILL.ru-RU.md", "с настоящими паролями или ключами"),
                         ("loci-inbox/SKILL.md", "real passwords or keys"),
                         ("loci-inbox/SKILL.md", "non-English book"),
                         ("loci-inbox/SKILL.md", "never guess from the filename"),
                         ("loci-inbox/SKILL.ru-RU.md", "настоящие пароли или ключи"),
                         ("loci-inbox/SKILL.ru-RU.md", "на языке оригинала"),
                         ("loci-inbox/SKILL.ru-RU.md", "не угадывайте по имени файла")):
        assert needle in (skills / name).read_text(encoding="utf-8"), name
    for name, needle in (("loci-inbox/SKILL.md", "deleting both the note and the file"),
                         ("loci-inbox/SKILL.ru-RU.md", "убрать и заметку, и сам файл"),
                         ("loci-inbox/SKILL.md", "Never put passwords, keys or contact details"),
                         ("loci-inbox/SKILL.ru-RU.md", "Никогда не переносите в summary пароли"),
                         ("loci-ingest-directory/SKILL.md", "Never ingest a file holding real passwords"),
                         ("loci-ingest-directory/SKILL.ru-RU.md", "Никогда не добавляйте файл с настоящими паролями"),
                         ("loci-ingest-directory/SKILL.md", "non-English book"),
                         ("loci-ingest-directory/SKILL.ru-RU.md", "на языке оригинала")):
        assert needle in (skills / name).read_text(encoding="utf-8"), name
    assert "file holding real passwords or keys" in " ".join(mcp_server.save_asset.__doc__.split())
    assert "Read the file first" in mcp_server.save_asset.__doc__
    assert "Leave out passwords, keys and contact details" in mcp_server.save_asset.__doc__
