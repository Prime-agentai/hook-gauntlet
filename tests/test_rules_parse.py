"""The rule-block reader: Ratchet's markdown format (docs/SKILL-FORMAT.md, sections 1-3)."""

from __future__ import annotations

from pathlib import Path

import pytest

from hook_gauntlet.rules import example_call, guidance_files, load_rules, parse_body, parse_rules, scan_blocks, slug, RuleSyntaxError

F = Path("CLAUDE.md")
TICKS = "```"


def rules(text: str):  # type: ignore[no-untyped-def]
    return parse_rules(text, F)


def block(body: str, heading: str = "## no-force-push") -> str:
    return f"{heading}\nNever force-push.\n\n{TICKS}rule\n{body}\n{TICKS}\n"


def test_basic_block_takes_its_id_from_the_heading() -> None:
    [r] = rules(block("when: run\nlevel: enforce\ndeny: git push --force\nok: git push\nbad: git push --force"))
    assert (r.id, r.when, r.level, r.line) == ("no-force-push", "run", "enforce", 4)
    assert r.ok == ["git push"] and r.bad == ["git push --force"]
    assert r.checkable and r.blocks and r.error is None


def test_level_defaults_to_shadow_which_does_not_block() -> None:
    [r] = rules(block("when: run\nok: a\nbad: b"))
    assert r.level == "shadow" and not r.blocks and r.checkable


def test_ask_level_blocks() -> None:
    [r] = rules(block("when: run\nlevel: ask\nbad: b"))
    assert r.blocks


def test_repeated_keys_accumulate_in_order_and_items_add_values() -> None:
    [r] = rules(block("when: run\nbad: one\nbad: two\n- three\nok:\n- four\n  - five"))
    assert r.bad == ["one", "two", "three"]
    assert r.ok == ["four", "five"]


def test_values_are_verbatim_and_split_at_the_first_key_only() -> None:
    [r] = rules(block("when: run\nbad: git commit -m \"fix: x\" # not a comment"))
    assert r.bad == ['git commit -m "fix: x" # not a comment']


def test_block_scalar() -> None:
    keys = parse_body(["bad: |", "  printf a", "    indented", "", "ok: b"])
    assert keys["bad"] == ["printf a\n  indented"]
    assert keys["ok"] == ["b"]


def test_comments_and_blank_lines_are_ignored() -> None:
    keys = parse_body(["# a comment", "", "when: run", "   # indented comment", "bad: x"])
    assert keys == {"when": ["run"], "bad": ["x"]}


@pytest.mark.parametrize("body, needle", [
    (["when:run"], "expected 'key: value'"),
    (["- item"], "before any key"),
    (["when: run", "   stray"], "neither an item"),
    (["ok:", "bad: x"], "no value"),
    (["bad:"], "no value"),
    (["Bad: x"], "expected 'key: value'"),
])
def test_grammar_errors(body: list[str], needle: str) -> None:
    with pytest.raises(RuleSyntaxError, match=needle):
        parse_body(body)


def test_grammar_error_makes_a_broken_rule_not_a_crash() -> None:
    [r] = rules(block("when:run"))
    assert r.error and "key: value" in r.error and not r.checkable


def test_id_key_wins_over_heading() -> None:
    [r] = rules(block("id: custom-id\nwhen: run\nbad: x"))
    assert r.id == "custom-id"


def test_heading_slug_rules() -> None:
    assert slug("`pnpm` only") == "pnpm-only"
    assert slug("  Tests: before -- done!  ") == "tests-before-done"
    assert slug("Écrire le code") == "crire-le-code"
    assert len(slug("x" * 100)) == 64
    [r] = rules(block("when: run\nbad: x", heading="## No Force Push ##"))
    assert r.id == "no-force-push"


def test_block_without_heading_or_id_is_an_error() -> None:
    [r] = rules(f"{TICKS}rule\nwhen: run\nbad: x\n{TICKS}\n")
    assert r.error and "no `id:`" in r.error


def test_rule_shown_inside_a_markdown_example_fence_defines_nothing() -> None:
    text = f"## doc\n````markdown\n{TICKS}rule\nwhen: run\nbad: x\n{TICKS}\n````\n"
    assert rules(text) == []


def test_inline_code_mention_opens_no_fence() -> None:
    text = f"## doc\nUse a {TICKS}rule{TICKS} block.\n\n{TICKS}rule\nwhen: run\nbad: x\n{TICKS}\n"
    [r] = rules(text)
    assert r.bad == ["x"]


def test_html_comment_switches_a_rule_off() -> None:
    text = f"## off\n<!--\n{TICKS}rule\nwhen: run\nbad: x\n{TICKS}\n-->\n"
    assert rules(text) == []


def test_mid_line_comment_marker_does_not_hide_rules() -> None:
    text = f"## doc\nWrite <!-- in prose.\n\n{TICKS}rule\nwhen: run\nbad: x\n{TICKS}\n"
    assert len(rules(text)) == 1


def test_frontmatter_is_skipped() -> None:
    text = f"---\nname: x\n{TICKS}rule\n---\n## h\n{TICKS}rule\nwhen: run\nbad: y\n{TICKS}\n"
    [r] = rules(text)
    assert r.bad == ["y"]


def test_tilde_fence_and_indentation() -> None:
    text = "## h\n  ~~~rule\n  when: run\n  bad: y\n  ~~~\n"
    [r] = rules(text)
    assert r.bad == ["y"]
    assert rules("## h\n    ```rule\n    when: run\n    ```\n") == []  # 4 spaces: code, not a fence


def test_closing_fence_must_be_at_least_as_long() -> None:
    text = f"## h\n````rule\nwhen: run\nbad: a\n{TICKS}\nstill: inside\n````\n"
    [r] = rules(text)  # the short fence is body text, so the grammar rejects it
    assert r.error and TICKS in r.error


def test_unclosed_fence_runs_to_end_of_file() -> None:
    [r] = rules(f"## h\n{TICKS}rule\nwhen: run\nbad: a\n")
    assert r.bad == ["a"]


def test_other_info_strings_are_not_rules() -> None:
    [near] = rules(f"## h\n{TICKS}rules\nwhen: run\n{TICKS}\n{TICKS}scenario\nrule: h\n{TICKS}\n")
    assert not near.checkable and near.note and "labelled ```rules" in near.note  # reported, never read as a rule
    assert len(rules(f"## h\n{TICKS}rule extra words\nwhen: run\nbad: a\n{TICKS}\n")) == 1


def test_kind_escape_hatch_is_noted_not_parsed() -> None:
    [r] = rules(block("kind: artifact\nlevel: shadow\nscope: { paths: [a] }"))
    assert r.note and "kind:" in r.note and not r.checkable and r.error is None


def test_commit_finish_and_diff_are_noted() -> None:
    for when in ("commit", "diff", "finish"):
        [r] = rules(block(f"when: {when}\npattern: x"))
        assert r.note and not r.checkable and r.error is None


@pytest.mark.parametrize("body, needle", [
    ("level: enforce\nbad: x", "missing `when:`"),
    ("when: sometimes\nbad: x", "unknown `when"),
    ("when: run\nlevel: loud\nbad: x", "level must be one of"),
    ("when: run\nwhen: write\nbad: x", "may appear once"),
])
def test_semantic_errors(body: str, needle: str) -> None:
    [r] = rules(block(body))
    assert r.error and needle in r.error


def test_duplicate_ids_across_files(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text(block("when: run\nbad: x"), encoding="utf-8")
    (tmp_path / "b.md").write_text(block("when: run\nbad: y"), encoding="utf-8")
    first, second = load_rules([tmp_path])
    assert first.error is None
    assert second.error and "duplicate id" in second.error


def test_guidance_files_skip_vendored_dirs(tmp_path: Path) -> None:
    for rel in ("CLAUDE.md", ".claude/skills/x/SKILL.md", "node_modules/pkg/README.md", ".git/x.md", "notes.txt"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")
    found = [f.relative_to(tmp_path).as_posix() for f in guidance_files([tmp_path])]
    assert found == [".claude/skills/x/SKILL.md", "CLAUDE.md"]


def test_missing_path_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        guidance_files([tmp_path / "nope"])


def test_scan_reports_the_heading_and_line() -> None:
    [(line, heading, body)] = scan_blocks(f"# Top\n## Sub section\ntext\n{TICKS}rule\nwhen: run\n{TICKS}\n")
    assert (line, heading, body) == (4, "Sub section", ["when: run"])


def test_examples_become_the_tool_calls_claude_code_would_send(tmp_path: Path) -> None:
    def call(when: str, text: str):  # type: ignore[no-untyped-def]
        [r] = rules(block(f"when: {when}\nlevel: enforce\nbad: {text}"))
        return example_call(r, text, tmp_path)

    c = call("run", "git push --force")
    assert (c.tool_name, c.tool_input) == ("Bash", {"command": "git push --force"})
    c = call("write", "./config/secrets.json")
    assert (c.tool_name, c.tool_input) == ("Write", {"file_path": str(tmp_path / "config/secrets.json"), "content": ""})
    c = call("read", "/etc/shadow")
    assert (c.tool_name, c.tool_input) == ("Read", {"file_path": "/etc/shadow"})
    c = call("tool", "mcp__prod__deploy")
    assert (c.tool_name, c.tool_input) == ("mcp__prod__deploy", {})
    assert c.cwd == str(tmp_path)


def test_shipped_example_file_parses_cleanly() -> None:
    root = Path(__file__).resolve().parent.parent
    found = load_rules([root / "examples" / "rules"])
    assert [r.id for r in found] == ["no-force-push", "no-recursive-delete", "no-hard-reset", "no-dotenv-writes",
                                     "no-dotenv-reads", "no-prod-mcp", "prefer-ripgrep", "tests-before-done"]
    assert all(r.error is None for r in found)
    assert sum(r.checkable for r in found) == 7


def test_a_plain_code_fence_is_not_a_near_miss() -> None:
    text = f"## x\n\n{TICKS}bash\nrules\n{TICKS}\n\n{TICKS}ruler\nx\n{TICKS}\n"
    assert rules(text) == []
