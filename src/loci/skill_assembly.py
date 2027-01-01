"""
Assemble a skill from the packaged procedure and the user's own additions.

A skill has two halves. The packaged half is `loci/skills/<name>/SKILL.md`,
the procedure Loci ships and tests. The user's half is one Markdown file per
skill in the vault, `vault/skills/<name>.md`, seeded once from the stub in
`skills/references/` and never overwritten by an upgrade. `read_skill` returns
the two joined, with a preamble that says how they combine: the user's file
wins wherever it disagrees with the packaged procedure, except under headings
marked 🔒 (which hold regardless of it). The user's save policy
(`vault/skills/behavior.yaml` plus any `review_before_save` force, as
`read_meta("behavior")` reports it) outranks the user's file as well.

The copy Claude Code loads from ~/.claude/skills/ is a stub that does nothing
but call `read_skill` (see skills_install.py). That is what makes the overlay
reachable at all: a skill that ran from its local copy would never see the
user's file, and the previous design — a full local copy with a version check
that only deferred to the server when the number moved — was exactly that. An
edit to the packaged procedure is live the moment the MCP server reads it;
nothing has to be reinstalled.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from loci.language import DEFAULT_LANGUAGE
from loci.tools import fs_retry

SKILLS_DIR = Path(__file__).parent / "skills"
REFERENCES_DIR = SKILLS_DIR / "references"

# The overlay's name in references/. The seed keeps the `-user` suffix because
# it sits beside the canonical meta files there and would otherwise read as one
# of them; in the vault the directory already says whose the file is.
SEED_SUFFIX = "-user.md"

# Where the user's half of every skill lives, relative to the vault root.
# Before META_VERSION 14 these sat in `meta/` under their seed name — see
# legacy_overlay_path(), which the vault upgrade uses to move them.
OVERLAY_DIR = "skills"

# The marker on a heading in the packaged procedure that the user's additions
# cannot override. Prose, not enforcement: the preamble tells the model how to
# treat it, and test_skill_files.py checks the procedures actually use it.
PROTECTED = "🔒"

OVERLAY_HEADING = "Your additions"

# Policy knobs an overlay may declare it overrides, in an optional frontmatter
# block at the top of the file: `overrides: [review_before_save]`. A declared
# override is compared with the current save policy on every read_skill; when
# the policy does not do what the declaration means (review_before_save — review
# is enforced; automatic_saving — saving is not automatic; ask_first — some type
# asks first) a line above the additions says so. The save policy outranks the
# file, so a disagreeing override is a contradiction the user should hear about.
OVERRIDE_KNOBS = ("automatic_saving", "ask_first", "review_before_save")


def split_overlay(text: str) -> tuple[list[str], list[str], str]:
    """(known knobs the overlay declares it overrides, unknown knobs, text without frontmatter)."""
    frontmatter, body = split_frontmatter(text)
    if not frontmatter:
        return [], [], text
    inner = "\n".join(frontmatter.splitlines()[1:-1])
    try:
        data = yaml.safe_load(inner)
    except yaml.YAMLError:
        data = None
    raw = data.get("overrides") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return [], [], body
    names = [str(name) for name in raw]
    return (
        [name for name in names if name in OVERRIDE_KNOBS],
        [name for name in names if name not in OVERRIDE_KNOBS],
        body,
    )


def _policy_lacks(knob: str) -> bool:
    """True when the current save policy does not do what declaring `knob` means."""
    from loci import review_gate
    from loci.tools import behavior_rules

    if knob == "review_before_save":
        return not review_gate.review_required()
    policy = behavior_rules.load()
    if knob == "automatic_saving":
        value = policy.get("automatic_saving", False)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "on", "yes"}
        return bool(value)
    if knob == "ask_first":
        asked = policy.get("ask_first")
        return not (isinstance(asked, list) and asked)
    return False


def _override_lines(text: str, language: str | None) -> tuple[list[str], str]:
    """(lines shown above the additions, the overlay without its frontmatter)."""
    known, unknown, body = split_overlay(text)
    russian = language == "ru-RU"
    lines = []
    for knob in known:
        if _policy_lacks(knob):
            lines.append(
                (
                    f"Объявленное в этом файле переопределение `{knob}` расходится с "
                    "текущей политикой сохранения — скажите об этом пользователю одной "
                    "строкой."
                    if russian
                    else f"This file declares an override of `{knob}`, but the current "
                    "save policy does not do that — tell the user in one line."
                )
            )
    for knob in unknown:
        lines.append(
            (
                f"Неизвестный ключ переопределения `{knob}` (известные: "
                f"{', '.join(OVERRIDE_KNOBS)}) — проигнорирован."
                if russian
                else f"Unknown override knob `{knob}` (known: "
                f"{', '.join(OVERRIDE_KNOBS)}) — ignored."
            )
        )
    return lines, body


def canonical_path(skill: str, language: str | None = None) -> Path:
    """The packaged SKILL.md for a skill; FileNotFoundError if it does not ship.

    With a language other than English, the translation `SKILL.<language>.md`
    beside it when there is one; a skill not translated yet serves the English
    procedure rather than failing.
    """
    p = SKILLS_DIR / skill / "SKILL.md"
    if not p.is_file():
        raise FileNotFoundError(f"Skill file not found: {p}")
    if language and language != DEFAULT_LANGUAGE:
        localized = p.with_name(f"SKILL.{language}.md")
        if localized.is_file():
            return localized
    return p


def seed_filename(skill: str) -> str:
    """The overlay seed's name in references/."""
    return f"{skill}{SEED_SUFFIX}"


def overlay_filename(skill: str) -> str:
    """The overlay's name inside the vault."""
    return f"{skill}.md"


def overlay_path(vault_root: Path, skill: str) -> Path:
    return vault_root / OVERLAY_DIR / overlay_filename(skill)


def legacy_overlay_path(vault_root: Path, skill: str) -> Path:
    """Where the overlay lived before META_VERSION 14.

    Only the vault upgrade reads this — everything else goes through
    overlay_path(). A vault that has been upgraded no longer has the file.
    """
    return vault_root / "meta" / seed_filename(skill)


def overlay_display(skill: str) -> str:
    """How the overlay's location is named to the model, in prose."""
    return f"`vault/{OVERLAY_DIR}/{overlay_filename(skill)}`"


def split_frontmatter(text: str) -> tuple[str, str]:
    """(frontmatter block including its `---` fences, body after it).

    A file with no frontmatter is all body. The fences are kept on the
    frontmatter so a caller can write it back out verbatim — the stub
    generator does, so Claude Code sees the same name and trigger description
    the packaged skill declares.
    """
    if not text.startswith("---\n"):
        return "", text
    end = text.find("\n---\n", 4)
    if end == -1:
        return "", text
    return text[: end + len("\n---\n")], text[end + len("\n---\n"):]


def read_overlay(vault_root: Path | None, skill: str) -> tuple[str, bool] | None:
    """(the user's additions for a skill, whether they came from the vault),
    or None when there is no vault to hold them.

    A vault seeded before the overlay existed falls back to the packaged seed,
    the same way read_meta does for any meta file that has not been seeded yet.
    The flag is False on that path so assemble() can label the fallback as what
    it is: an unreachable or unseeded vault file reads the same as an empty
    one, and the model should not report "no rules" off the back of the seed.
    """
    if vault_root is None:
        return None
    p = overlay_path(vault_root, skill)
    if p.exists():
        return p.read_text(encoding="utf-8"), True
    p = REFERENCES_DIR / seed_filename(skill)
    if not p.exists():
        return None
    return p.read_text(encoding="utf-8"), False


def _preamble(skill: str, language: str | None = None) -> str:
    if language == "ru-RU":
        return (
            f"# {skill}\n\n"
            "Следуйте этому документу на протяжении всего взаимодействия. Он состоит из "
            "двух частей: поставляемая процедура, а затем **Your additions** — правила "
            f"пользователя из {overlay_display(skill)}. Если они расходятся, главнее "
            "дополнения пользователя; исключение — разделы под заголовками с меткой "
            f"{PROTECTED}, они действуют всегда. Политика сохранения — "
            "`vault/skills/behavior.yaml` плюс принудительный `review_before_save` из "
            "настроек, в том виде, как её отдаёт `loci__read_meta(file=\"behavior\")`, — "
            "тоже главнее дополнений: если правило ей противоречит (например, требует "
            "подтверждения новой записи, которую политика сохраняет автоматически), "
            "действуйте по политике и одной строкой скажите пользователю, что правило и "
            "политика расходятся. Чтобы изменить дополнения, вызовите "
            f'`loci__write_skill(skill="{skill}", content=...)` — `content` **заменяет** '
            "файл целиком, поэтому, чтобы добавить правило и сохранить прежние, передайте "
            "`append=True`. Поставляемую процедуру отсюда не изменить. Инструменты ниже "
            "записаны как `loci__<tool>`; ваш клиент может показывать тот же инструмент "
            "как `mcp__loci__<tool>` или `mcp_loci_<tool>`.\n"
        )
    return (
        f"# {skill}\n\n"
        "Follow this document for the whole interaction. It has two parts: the "
        "packaged procedure, then **Your additions** — the rules the user keeps in "
        f"{overlay_display(skill)}. Where the two disagree, the user's "
        f"additions win, except under headings marked {PROTECTED}: those hold no "
        "matter what the additions say. The user's save policy, as "
        "`loci__read_meta(file=\"behavior\")` reports it (`vault/skills/behavior.yaml` "
        "plus any `review_before_save` force), outranks the additions too: where an "
        "addition contradicts the policy (asking to confirm a new save the policy "
        "makes automatic, say), follow the policy and tell the user in one line "
        "that the two disagree. To change the additions, call "
        f'`loci__write_skill(skill="{skill}", content=...)` — `content` **replaces** '
        "the whole file, so pass `append=True` to add a rule and keep the ones "
        "already there. The packaged procedure is not editable from here. Tools "
        "are written `loci__<tool>` below; your client may show the same tool as "
        "`mcp__loci__<tool>` or `mcp_loci_<tool>`.\n"
    )


def assemble(skill: str, vault_root: Path | None, language: str | None = None) -> str:
    """The text `read_skill` returns: preamble, packaged procedure, user additions."""
    path = canonical_path(skill, language)
    _, body = split_frontmatter(path.read_text(encoding="utf-8"))
    overlay = read_overlay(vault_root, skill)
    # The preamble follows the procedure actually served, not the setting: a
    # skill with no translation yet is English all the way through.
    served = language if path.name != "SKILL.md" else None

    parts = [_preamble(skill, served), "---\n", body.strip("\n") + "\n", "---\n"]
    russian = served == "ru-RU"
    if overlay is None:
        parts.append(
            f"# {OVERLAY_HEADING}\n\n"
            + (
                "_Хранилище ещё не настроено, поэтому дополнения пользователя загрузить "
                "не удалось. Они начнут действовать со следующего вызова — после "
                "`loci__set_vault_root`._\n"
                if russian
                else "_No vault is configured yet, so the user's additions could not be "
                "loaded. They apply from the next call once `loci__set_vault_root` "
                "has run._\n"
            )
        )
    else:
        text, from_vault = overlay
        notes, text = _override_lines(text, served)
        where = overlay_display(skill)
        if not from_vault:
            where = (
                f"поставляемый вариант — файла {where} в хранилище пока нет, "
                "поэтому правила пользователя могли не загрузиться"
                if russian
                else f"packaged default — {where} is not in the vault yet, so the "
                "user may have rules that could not be loaded"
            )
        note_block = "".join(f"- {line}\n" for line in notes) + ("\n" if notes else "")
        parts.append(
            f"# {OVERLAY_HEADING} ({where})\n\n" + note_block + text.strip("\n") + "\n"
        )
    return "\n".join(parts)


def write_overlay(vault_root: Path, skill: str, content: str, append: bool = False) -> Path:
    """Write the user's additions for a skill. Returns the path written.

    The packaged procedure is never touched: canonical_path() is called only so
    an unknown skill name fails the same way read_skill does, rather than
    creating an overlay nothing will ever read.
    """
    canonical_path(skill)
    p = overlay_path(vault_root, skill)
    p.parent.mkdir(parents=True, exist_ok=True)
    if append:
        # read_overlay, not p.read_text: a vault that predates the overlay has
        # only the packaged stub, and an append should land under its header.
        existing = (read_overlay(vault_root, skill) or ("", False))[0]
        if existing and not existing.endswith("\n"):
            existing += "\n"
        content = existing + "\n" + content
    fs_retry.write_utf8(p, content)
    return p
