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
`read_meta("behavior")` reports it) outranks the user's file as well. A stamp
in the state dir beside config.yml records which packaged procedure (per
shipped language) an overlay was last written against by `write_skill`; when
it differs, `read_skill` adds one staleness note above the additions. The
stamp is informational and never gates what is served.

The copy Claude Code loads from ~/.claude/skills/ is a stub that does nothing
but call `read_skill` (see skills_install.py). That is what makes the overlay
reachable at all: a skill that ran from its local copy would never see the
user's file, and the previous design — a full local copy with a version check
that only deferred to the server when the number moved — was exactly that. An
edit to the packaged procedure is live the moment the MCP server reads it;
nothing has to be reinstalled.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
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
# block at the top of the file: `overrides: [review_before_save]`. Declaring a
# knob asserts the stance the file's rules rest on; a line above the additions
# appears when the effective save policy lacks that stance — the policy
# outranks the file, so a disagreeing override is a contradiction the user
# should hear about. All three are judged at the top level (the global knob;
# per-type `types:` rules are not consulted):
#   review_before_save — every save is reviewed before it is written;
#   automatic_saving   — saves go straight through without review;
#   ask_first          — the global policy asks before saving something.
OVERRIDE_KNOBS = ("automatic_saving", "ask_first", "review_before_save")

_PARSE_FAILED = object()


def _frontmatter_data(frontmatter: str):
    inner = "\n".join(frontmatter.splitlines()[1:-1])
    try:
        return yaml.safe_load(inner)
    except Exception:  # malformed YAML — PyYAML constructors raise more than YAMLError
        return _PARSE_FAILED


_OVERRIDES_KEY = re.compile(r"^\s*['\"]?overrides['\"]?\s*:", re.MULTILINE)


def _wants_overrides(frontmatter: str) -> bool:
    """True when a frontmatter block looks like a pure overrides declaration,
    valid or not — so a malformed one is reported instead of silently replaced.
    A block that mixes `overrides` with other keys is prose, not an attempt."""
    if not frontmatter:
        return False
    data = _frontmatter_data(frontmatter)
    if isinstance(data, dict):
        return set(data) == {"overrides"}
    return data is _PARSE_FAILED and bool(_OVERRIDES_KEY.search(frontmatter))


def _override_list(frontmatter: str) -> list[str] | None:
    """The overrides list in a frontmatter block, deduplicated, or None when the
    block is not a pure overrides declaration (another key beside `overrides`,
    no `overrides` key, not a list, malformed YAML). Non-string entries are kept
    as `repr(name)` so they are reported as unknown knobs rather than dropped."""
    data = _frontmatter_data(frontmatter)
    if not isinstance(data, dict) or set(data) != {"overrides"}:
        return None
    raw = data.get("overrides")
    if not isinstance(raw, list):
        return None
    names: list[str] = []
    for name in raw:
        label = name if isinstance(name, str) else repr(name)
        if label not in names:
            names.append(label)
    return names


def split_overlay(text: str) -> tuple[list[str], list[str], str]:
    """(known override knobs, unknown override knobs, overlay without its frontmatter).

    Only a leading block that parses to a mapping with an `overrides` list is
    taken as metadata; anything else — no block, other keys, malformed YAML, a
    scalar — is prose and is returned as written, so nothing a user wrote is
    ever hidden by the parser."""
    frontmatter, body = split_frontmatter(text)
    if not frontmatter:
        return [], [], text
    names = _override_list(frontmatter)
    if names is None:
        return [], [], text
    return (
        [name for name in names if name in OVERRIDE_KNOBS],
        [name for name in names if name not in OVERRIDE_KNOBS],
        body,
    )


def _truthy(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "on", "yes"}
    return bool(value)


def _knob_missing(knob: str, policy: dict, review_forced: bool) -> bool:
    """True when the effective save policy does not have the stance that
    declaring `knob` asserts (see OVERRIDE_KNOBS). Judged at the top level:
    per-type `types:` rules are not consulted. A manual policy
    (`automatic_saving: false`) reviews every save at the top level, so it
    satisfies the review_before_save and ask_first stances too."""
    automatic = _truthy(policy.get("automatic_saving", False))
    asked = policy.get("ask_first")
    if isinstance(asked, list):
        asks_list = bool(asked)
    else:
        from loci.tools import behavior_rules

        # the same fallback save_is_automatic uses for a hand-edited non-list
        asks_list = bool(behavior_rules.packaged_ask_first())
    if knob == "review_before_save":
        return not (review_forced or not automatic)
    if knob == "automatic_saving":
        return review_forced or not automatic
    if knob == "ask_first":
        return not (review_forced or not automatic or asks_list)
    return False


def _override_lines(text: str, language: str | None, vault_root=None) -> tuple[list[str], str]:
    """(lines shown above the additions, the overlay without its frontmatter)."""
    known, unknown, body = split_overlay(text)
    russian = language == "ru-RU"
    lines = []
    if known:
        from loci import review_gate
        from loci.tools import behavior_rules

        policy = behavior_rules.load(vault_root)
        forced = review_gate.review_required()
        for knob in known:
            if _knob_missing(knob, policy, forced):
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


def override_warnings(text: str) -> list[str]:
    """Problems with an overlay's overrides block, for the write_skill result:
    unknown knob names, or an `overrides` key that is not a list of names."""
    frontmatter, _ = split_frontmatter(text)
    if not frontmatter:
        return []
    data = _frontmatter_data(frontmatter)
    if not isinstance(data, dict):
        if data is _PARSE_FAILED and _OVERRIDES_KEY.search(frontmatter):
            return ["the `overrides` frontmatter could not be read (malformed YAML)"]
        return []
    if "overrides" not in data:
        return []
    if set(data) != {"overrides"}:
        return ["`overrides` must be the only key in its frontmatter block"]
    raw = data["overrides"]
    if not isinstance(raw, list):
        return ["`overrides` must be a list of knob names"]
    unknown = []
    for name in raw:
        label = name if isinstance(name, str) else repr(name)
        if not (isinstance(name, str) and name in OVERRIDE_KNOBS) and label not in unknown:
            unknown.append(label)
    if unknown:
        return [
            f"unknown override knob(s): {', '.join(unknown)} "
            f"(known: {', '.join(OVERRIDE_KNOBS)})"
        ]
    return []


def _overrides_frontmatter(names: list[str]) -> str:
    dumped = yaml.safe_dump(
        {"overrides": names},
        default_flow_style=None,
        sort_keys=False,
        allow_unicode=True,
    ).strip()
    return f"---\n{dumped}\n---\n"


# A sidecar in the Loci state dir (next to config.yml, like notice-state.json)
# remembers which packaged procedure each overlay was last written against, so
# read_skill can say once that the procedure changed since the rules were written.
STAMP_FILENAME = "skill-stamps.json"


def stamps_path() -> Path:
    """The stamp file, next to config.yml. Derived per call so LOCI_CONFIG redirects land here."""
    from loci.tools.vault_init import config_path

    return config_path().parent / STAMP_FILENAME


def _read_stamps_state() -> tuple[dict, bool]:
    """(stamps, readable). readable is False only when the file exists but
    could not be read at all (a transient lock); a corrupt file counts as
    readable and may be replaced. A rewrite must not turn an unreadable file
    into a one-entry one."""
    path = stamps_path()

    def _load():
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    try:
        data = fs_retry.retry_busy(_load)
    except FileNotFoundError:
        return {}, True
    except OSError:
        return {}, False
    except ValueError:  # corrupt JSON: ours to replace
        return {}, True
    return (data if isinstance(data, dict) else {}), True


def _write_stamps(data: dict) -> None:
    """Atomic replace through a unique temp file (fs_retry retries a transient
    Windows lock); the temp file is always cleaned up. No lock: two processes
    writing at once can still lose one update, and the cost is only a repeated
    or missed staleness note — never user content."""
    path = stamps_path()
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f"{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                json.dump(data, f, ensure_ascii=False)
            fs_retry.replace(tmp, path)
            tmp = None
        finally:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
    except (OSError, ValueError):  # pragma: no cover — read-only config dir / full disk
        pass


def _packaged_body(skill: str, language: str | None = None) -> str:
    _, body = split_frontmatter(canonical_path(skill, language).read_text(encoding="utf-8"))
    return body.strip("\n")


def _variants(skill: str) -> dict[str, str | None]:
    """The packaged procedure variants that ship for a skill: language tag ->
    the argument canonical_path takes to serve it (None for the English SKILL.md)."""
    variants: dict[str, str | None] = {DEFAULT_LANGUAGE: None}
    for p in sorted((SKILLS_DIR / skill).glob("SKILL.*.md")):
        tag = p.name[len("SKILL."):-len(".md")]
        variants[tag] = tag
    return variants


def procedure_digest(skill: str, language: str | None = None) -> str:
    """sha256 of the packaged procedure's text for `language`, frontmatter excluded."""
    return hashlib.sha256(_packaged_body(skill, language).encode("utf-8")).hexdigest()


def procedure_sections(skill: str, language: str | None = None) -> list[str]:
    """The packaged procedure's ATX headings (`#` to `######` + space) for
    `language`, in order — enough to name what changed. Lines inside ``` or ~~~
    code fences are skipped."""
    sections = []
    fence = None
    for line in _packaged_body(skill, language).splitlines():
        stripped = line.strip()
        if fence is None:
            opening = re.match(r"(`{3,}|~{3,})", stripped)
            if opening:
                fence = opening.group(1)
                continue
        elif stripped.startswith(fence):
            fence = None
            continue
        if fence is None and re.match(r"#{1,6}\s", stripped):
            sections.append(stripped)
    return sections


def _loci_version() -> str:
    try:
        from importlib.metadata import version

        return version("loci-vault")
    except Exception:
        return "unknown"


def _version_newer(a: str, b: str) -> bool:
    """True when `a` has a later numeric release than `b` (e.g. 0.12.0 > 0.11.1).
    Pre-release and local suffixes are ignored, so 0.11.0rc1 is not newer than
    0.11.0; anything without a leading numeric version is False."""
    ma = re.match(r"^\d+(?:\.\d+)*", str(a))
    mb = re.match(r"^\d+(?:\.\d+)*", str(b))
    if not ma or not mb:
        return False
    try:
        ta = [int(x) for x in ma.group().split(".")]
        tb = [int(x) for x in mb.group().split(".")]
    except ValueError:  # absurdly long digits; treat as unknown, not newer
        return False
    width = max(len(ta), len(tb))
    ta += [0] * (width - len(ta))
    tb += [0] * (width - len(tb))
    return ta > tb


def _vault_id(vault_root) -> str:
    """Short stable id of the vault a stamp belongs to, so two vaults sharing
    one config dir never read each other's stamps."""
    if vault_root is None:
        return ""
    return hashlib.sha256(str(Path(vault_root).resolve()).encode("utf-8")).hexdigest()[:12]


def _stamp_key(skill: str, tag: str, vault_root) -> str:
    return f"{skill}|{tag}|{_vault_id(vault_root)}"


def record_stamp(skill: str, vault_root=None, keep_pending: bool = False) -> None:
    """Remember the packaged procedures the overlay was just written against,
    one record per shipped variant: key `skill|language-tag|vault-id`.

    With `keep_pending` (an append), a record whose procedure changed since it
    was stamped and has not been announced yet is left alone: an append does
    not review the existing rules, so it must not silence the notice."""
    version = _loci_version()
    data, readable = _read_stamps_state()
    if not readable:
        return
    for tag, lang in _variants(skill).items():
        key = _stamp_key(skill, tag, vault_root)
        new = {
            "loci_version": version,
            "procedure_sha": procedure_digest(skill, lang),
            "sections": procedure_sections(skill, lang),
        }
        old = data.get(key)
        if (
            keep_pending
            and isinstance(old, dict)
            and old.get("procedure_sha") != new["procedure_sha"]
            and old.get("notified_sha") != new["procedure_sha"]
        ):
            continue  # unannounced change stays pending across an append
        data[key] = new
    _write_stamps(data)


# Staleness notes, one per language that ships a template; anything without one
# falls back to English.
_STALE_TEMPLATES = {
    "en": (
        "Note: the packaged `{skill}` procedure changed since these additions were "
        "written{detail}. Skim the additions for rules the new procedure supersedes, "
        "and tell the user in one line that the procedure changed.",
        "added: ",
        "removed: ",
    ),
    "ru-RU": (
        "Примечание: поставляемая процедура `{skill}` изменилась с тех пор, как "
        "были написаны эти дополнения{detail}. Просмотрите дополнения — не устарели "
        "ли какие-то правила, — и одной строкой скажите пользователю, что процедура "
        "изменилась.",
        "добавлены: ",
        "удалены: ",
    ),
}


def _stale_notice(skill: str, language: str | None, vault_root=None) -> str | None:
    """A line for read_skill when the served procedure changed since the overlay
    was written. Said once per changed procedure (notified_sha), not every read.
    A stamp from a newer Loci version is a downgrade, not a change: silent."""
    if vault_root is None:
        return None
    tag = language or DEFAULT_LANGUAGE
    lang = None if tag == DEFAULT_LANGUAGE else tag
    key = _stamp_key(skill, tag, vault_root)
    records, readable = _read_stamps_state()
    if not readable:
        return None
    record = records.get(key)
    if not isinstance(record, dict):
        return None
    old_sha = record.get("procedure_sha")
    if not isinstance(old_sha, str) or not old_sha:
        return None
    new_sha = procedure_digest(skill, lang)
    if old_sha == new_sha or record.get("notified_sha") == new_sha:
        return None
    recorded_version = record.get("loci_version")
    current_version = _loci_version()
    if (
        isinstance(recorded_version, str)
        and recorded_version not in ("", "unknown")
        and current_version != "unknown"
        and _version_newer(recorded_version, current_version)
    ):
        return None
    old_sections = record.get("sections")
    if isinstance(old_sections, list):
        old_sections = [s for s in old_sections if isinstance(s, str)]
    else:
        old_sections = []
    new_sections = procedure_sections(skill, lang)
    added = [s for s in new_sections if s not in old_sections]
    removed = [s for s in old_sections if s not in new_sections]
    template, add_label, remove_label = _STALE_TEMPLATES.get(tag, _STALE_TEMPLATES[DEFAULT_LANGUAGE])
    bits = []
    if added:
        bits.append(add_label + ", ".join(added))
    if removed:
        bits.append(remove_label + ", ".join(removed))
    detail = f" ({'; '.join(bits)})" if bits else ""
    notice = template.format(skill=skill, detail=detail)
    record["notified_sha"] = new_sha
    records[key] = record
    _write_stamps(records)
    return notice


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
    the packaged skill declares. A UTF-8 BOM is ignored, and a closing fence
    that ends the file with no trailing newline still closes the block.
    """
    if text.startswith("\ufeff"):
        text = text[1:]
    if "\r\n" in text:
        text = text.replace("\r\n", "\n")
    if not text.startswith("---\n"):
        return "", text
    end = text.find("\n---\n", 4)
    if end != -1:
        return text[: end + len("\n---\n")], text[end + len("\n---\n"):]
    if text.endswith("\n---"):
        return text + "\n", ""
    return "", text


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
        notes, text = _override_lines(text, served, vault_root)
        stale = _stale_notice(skill, served, vault_root) if from_vault else None
        where = overlay_display(skill)
        if not from_vault:
            where = (
                f"поставляемый вариант — файла {where} в хранилище пока нет, "
                "поэтому правила пользователя могли не загрузиться"
                if russian
                else f"packaged default — {where} is not in the vault yet, so the "
                "user may have rules that could not be loaded"
            )
        note_lines = list(notes)
        if stale:
            note_lines.append(stale)
        header = (
            (
                "_Generated by Loci; not part of the file below:_\n"
                + "".join(f"- {line}\n" for line in note_lines)
                + "\n"
            )
            if note_lines
            else ""
        )
        parts.append(
            header + f"# {OVERLAY_HEADING} ({where})\n\n" + text.strip("\n") + "\n"
        )
    return "\n".join(parts)


def clean_leading(content: str) -> str:
    """Drop a leading BOM and any leading whitespace-only lines (LF or CRLF), so
    a frontmatter block behind them is still seen."""
    if content.startswith("\ufeff"):
        content = content[1:]
    while True:
        i = 0
        while i < len(content) and content[i] in " \t":
            i += 1
        if content.startswith("\r\n", i):
            content = content[i + 2:]
        elif content.startswith("\n", i):
            content = content[i + 1:]
        else:
            return content


def write_overlay(vault_root: Path, skill: str, content: str, append: bool = False) -> Path:
    """Write the user's additions for a skill. Returns the path written.

    The packaged procedure is never touched: canonical_path() is called only so
    an unknown skill name fails the same way read_skill does, rather than
    creating an overlay nothing will ever read.
    """
    canonical_path(skill)
    content = clean_leading(content)
    p = overlay_path(vault_root, skill)
    p.parent.mkdir(parents=True, exist_ok=True)
    if append:
        # read_overlay, not p.read_text: a vault that predates the overlay has
        # only the packaged stub, and an append should land under its header.
        existing = (read_overlay(vault_root, skill) or ("", False))[0]
        if existing and not existing.endswith("\n"):
            existing += "\n"
        content = _appended_overlay(existing, content)
    else:
        content = _kept_overrides(vault_root, skill, content)
    fs_retry.write_utf8(p, content)
    try:
        record_stamp(skill, vault_root, keep_pending=append)
    except Exception:  # a stamp failure must never fail a completed write
        pass
    return p


def _appended_overlay(existing: str, addition: str) -> str:
    """An appended addition that carries an overrides block: its names join the
    top frontmatter instead of landing mid-file, where it would be prose. An
    explicitly empty list (`overrides: []`) clears the declaration."""
    if existing.startswith("\ufeff"):
        existing = existing[1:]
    add_fm, add_body = split_frontmatter(addition)
    add_names = _override_list(add_fm) if add_fm else None
    if add_names is None:
        return existing + "\n" + addition
    ex_fm, ex_body = split_frontmatter(existing)
    ex_names = _override_list(ex_fm) if ex_fm else None
    body_tail = ex_body if ex_names is not None else existing
    if body_tail and not body_tail.endswith("\n"):
        body_tail += "\n"
    merged = list(ex_names or [])
    if add_names == []:
        merged = []  # an explicitly empty list clears the declaration
    else:
        for name in add_names:
            if name not in merged:
                merged.append(name)
    head = _overrides_frontmatter(merged) if merged else ""
    tail = add_body.lstrip("\n")
    return head + body_tail + ("\n" + tail if tail else "")


def _kept_overrides(vault_root: Path, skill: str, content: str) -> str:
    """Replacing the additions without an overrides declaration keeps the one
    the file already has: the model reads the additions from read_skill, which
    shows the rules without that block. `overrides: []` clears them."""
    try:
        existing = (read_overlay(vault_root, skill) or ("", False))[0]
    except UnicodeDecodeError:
        return content  # unreadable old file: nothing to keep, the replace repairs it
    ex_fm, _ = split_frontmatter(existing) if existing else ("", "")
    ex_names = _override_list(ex_fm) if ex_fm else None
    if not ex_names:
        return content
    if content.startswith("\ufeff"):
        content = content[1:]
    new_fm, _ = split_frontmatter(content)
    if new_fm and (_override_list(new_fm) is not None or _wants_overrides(new_fm)):
        return content  # the new content declares (or attempts) overrides
    return _overrides_frontmatter(ex_names) + content
