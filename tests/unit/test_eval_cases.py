"""evals/cases.py: the eval-case loader (AC-1.1). Pure parsing, small TOML files in tmp_path."""

from pathlib import Path

import pytest

from evals.cases import CASES_FILE, CallSpec, CaseError, World, load

VALID = """
[[case]]
id = "ok"
say = ["hello"]
expect.call = "list_report_types"
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "cases.toml"
    path.write_text(text)
    return path


def load_text(tmp_path: Path, text: str) -> list:
    return load(write(tmp_path, text))


# --- the real file ---------------------------------------------------------------------


def test_real_cases_file_loads() -> None:
    cases = load(CASES_FILE)

    ids = [c.id for c in cases]
    # No exact count: adding a case must not break this test.
    assert len(set(ids)) == len(ids)
    assert all(c.say for c in cases)
    assert {"missing-month", "exists", "redo", "already-running", "status-from-history"} <= set(ids)
    # Phase 4: two report types.
    assert {"ops-by-topic", "mbr-by-topic", "ambiguous-type", "other-type-deck"} <= set(ids)
    by_id = {c.id: c for c in cases}
    assert by_id["other-type-deck"].world.has_deck("mbr", "2026-09")
    assert not by_id["other-type-deck"].world.has_deck("ops", "2026-09")
    assert len(by_id["ops-by-topic"].expect.call_any) == 2


def test_real_cases_file_details() -> None:
    by_id = {c.id: c for c in load(CASES_FILE)}

    assert by_id["exists"].world == World(decks={"mbr": ("2026-09",)})
    assert by_id["redo"].world == World(decks={"mbr": ("2026-09",)})
    assert by_id["already-running"].world == World(running={"mbr": ("2026-09",)})
    assert by_id["missing-month"].expect.asks is True
    assert by_id["status-from-history"].history[0]["role"] == "user"
    assert by_id["recent"].expect.call == CallSpec("list_recent_reports", {"limit": 3})


# --- valid shapes ----------------------------------------------------------------------


def test_minimal_case_defaults(tmp_path: Path) -> None:
    (case,) = load_text(tmp_path, VALID)

    assert case.id == "ok"
    assert case.say == ("hello",)
    assert case.confirm is True
    assert case.history == ()
    assert case.world == World()
    assert case.expect.call == CallSpec(name="list_report_types", args={}, first=False)


def test_call_as_bare_string_and_as_table(tmp_path: Path) -> None:
    cases = load_text(
        tmp_path,
        """
[[case]]
id = "bare"
say = ["x"]
expect.call = "generate_report"
expect.no_call = ["get_report_status"]

[[case]]
id = "table"
say = ["x"]
expect.call = { name = "generate_report", args = { month = "2026-09", regenerate = false }, first = true }
expect.no_call = [{ name = "generate_report", args = { regenerate = true } }]
expect.max_calls = { generate_report = 1 }
""",
    )
    bare, table = cases

    assert bare.expect.call == CallSpec("generate_report")
    assert bare.expect.no_call == (CallSpec("get_report_status"),)
    assert table.expect.call == CallSpec(
        "generate_report", {"month": "2026-09", "regenerate": False}, first=True
    )
    assert table.expect.no_call == (CallSpec("generate_report", {"regenerate": True}),)
    assert table.expect.max_calls == {"generate_report": 1}


def test_history_world_confirm_and_regexes(tmp_path: Path) -> None:
    (case,) = load_text(
        tmp_path,
        """
[[case]]
id = "full"
say = ["a", "b"]
confirm = false
history = [{ role = "user", content = "hi" }, { role = "assistant", content = "hello" }]
world.decks = { mbr = ["2026-09"] }
world.running = { mbr = ["2026-10"] }
expect.asks = true
expect.reply_has = ["sept(ember)?"]
expect.reply_lacks = ["check again"]
""",
    )

    assert case.say == ("a", "b")
    assert case.confirm is False
    assert case.history == (
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    )
    assert case.world == World(decks={"mbr": ("2026-09",)}, running={"mbr": ("2026-10",)})
    assert case.expect.asks is True
    assert case.expect.reply_has == ("sept(ember)?",)
    assert case.expect.reply_lacks == ("check again",)


# --- AC-1.1: per-type world tables -----------------------------------------------------


def test_world_tables_are_per_report_type(tmp_path: Path) -> None:
    (case,) = load_text(
        tmp_path,
        """
[[case]]
id = "per-type"
say = ["x"]
expect.asks = true
world.decks = { mbr = ["2026-09", "2026-08"] }
world.running = { mbr = [] }
""",
    )

    assert case.world.decks == {"mbr": ("2026-09", "2026-08")}
    assert case.world.running == {"mbr": ()}
    assert case.world.has_deck("mbr", "2026-08")
    assert not case.world.has_deck("mbr", "2026-10")
    assert not case.world.is_running("mbr", "2026-09")


def test_world_helpers_look_up_by_type_and_month() -> None:
    world = World(decks={"mbr": ("2026-09",)}, running={"ops": ("2026-10",)})

    assert world.has_deck("mbr", "2026-09")
    assert not world.has_deck("ops", "2026-09")  # same month, other type
    assert not world.has_deck("mbr", "2026-10")
    assert world.is_running("ops", "2026-10")
    assert not world.is_running("mbr", "2026-10")
    assert not World().has_deck("mbr", "2026-09")
    assert not World().is_running("mbr", "2026-09")


# --- AC-1.1: malformed files fail with a message naming the case -----------------------


@pytest.mark.parametrize(
    ("body", "message"),
    [
        # unknown keys, at every level
        ('say = ["x"]\nexpect.call = "list_report_types"\ncolour = 1', "unknown key(s) colour"),
        ('say = ["x"]\nexpect.call = "list_report_types"\nexpect.colour = 1', "expect: unknown"),
        ('say = ["x"]\nexpect.asks = true\nworld.colour = ["2026-09"]', "world: unknown"),
        (
            'say = ["x"]\nexpect.asks = true\nhistory = [{ role = "user", content = "hi", x = 1 }]',
            "history: unknown key(s) x",
        ),
        (
            'say = ["x"]\nexpect.call = { name = "list_report_types", colour = 1 }',
            "expect.call: unknown key(s) colour",
        ),
        # say
        ("say = []\nexpect.asks = true", "say is empty"),
        ('say = [""]\nexpect.asks = true', "say: must be a list of non-empty strings"),
        ('say = "x"\nexpect.asks = true', "say: must be a list of non-empty strings"),
        ("expect.asks = true", "say: must be a list"),
        # expect
        ('say = ["x"]', "missing expect"),
        ('say = ["x"]\nexpect = {}', "expect must be a non-empty table"),
        # unknown tool names
        ('say = ["x"]\nexpect.call = "make_coffee"', "expect.call: unknown tool 'make_coffee'"),
        ('say = ["x"]\nexpect.no_call = ["make_coffee"]', "expect.no_call: unknown tool"),
        ('say = ["x"]\nexpect.max_calls = { make_coffee = 1 }', "expect.max_calls"),
        ('say = ["x"]\nexpect.max_calls = { generate_report = -1 }', "expect.max_calls"),
        ('say = ["x"]\nexpect.max_calls = { generate_report = true }', "expect.max_calls"),
        ('say = ["x"]\nexpect.call = { args = { month = "2026-09" } }', "unknown tool None"),
        # bad regex
        ('say = ["x"]\nexpect.reply_has = ["(unclosed"]', "expect.reply_has: bad regex"),
        ('say = ["x"]\nexpect.reply_lacks = ["[a-"]', "expect.reply_lacks: bad regex"),
        # world tables (AC-1.1): per type, known types only, YYYY-MM months
        (
            'say = ["x"]\nexpect.asks = true\nworld.decks = ["2026-09"]',
            "world.decks must be a table of report type = [months]",
        ),
        (
            'say = ["x"]\nexpect.asks = true\nworld.running = "2026-09"',
            "world.running must be a table of report type = [months]",
        ),
        (
            'say = ["x"]\nexpect.asks = true\nworld.decks = { ops2 = ["2026-09"] }',
            "world.decks has unknown report type(s) ['ops2']",
        ),
        (
            'say = ["x"]\nexpect.asks = true\nworld.running = { mbr = ["2026-09"], zz = [] }',
            "world.running has unknown report type(s) ['zz']",
        ),
        (
            'say = ["x"]\nexpect.asks = true\nworld.decks = { mbr = ["2026-9"] }',
            "world.decks months must be YYYY-MM, got ['2026-9']",
        ),
        (
            'say = ["x"]\nexpect.asks = true\nworld.running = { mbr = ["September"] }',
            "world.running months must be YYYY-MM",
        ),
        (
            'say = ["x"]\nexpect.asks = true\nworld.decks = { mbr = "2026-09" }',
            "world.decks.mbr: must be a list of non-empty strings",
        ),
        # `first` only in expect.call
        (
            'say = ["x"]\nexpect.no_call = [{ name = "generate_report", first = true }]',
            "expect.no_call: unknown key(s) first",
        ),
        (
            'say = ["x"]\nexpect.call = { name = "generate_report", first = "yes" }',
            "first must be true or false",
        ),
        # other field types
        ('say = ["x"]\nexpect.asks = true\nconfirm = "yes"', "confirm must be true or false"),
        ('say = ["x"]\nexpect.asks = "yes"', "asks: must be true or false"),
        (
            'say = ["x"]\nexpect.asks = true\nhistory = [{ role = "system", content = "x" }]',
            "role user|assistant",
        ),
    ],
)
def test_malformed_case_names_the_case(tmp_path: Path, body: str, message: str) -> None:
    path = write(tmp_path, f'[[case]]\nid = "bad-one"\n{body}\n')

    with pytest.raises(CaseError) as e:
        load(path)

    assert "case 'bad-one'" in str(e.value)
    assert message in str(e.value)


def test_duplicate_id(tmp_path: Path) -> None:
    with pytest.raises(CaseError, match=r"case 'ok': duplicate id"):
        load_text(tmp_path, VALID + VALID)


def test_missing_id_names_the_position(tmp_path: Path) -> None:
    text = VALID + '\n[[case]]\nsay = ["x"]\nexpect.asks = true\n'

    with pytest.raises(CaseError, match=r"case #2: missing id"):
        load_text(tmp_path, text)


def test_unknown_top_level_key(tmp_path: Path) -> None:
    with pytest.raises(CaseError, match=r"cases file: unknown key\(s\) title"):
        load_text(tmp_path, 'title = "x"\n' + VALID)


def test_no_cases(tmp_path: Path) -> None:
    with pytest.raises(CaseError, match="no \\[\\[case\\]\\] entries"):
        load_text(tmp_path, "")


def test_call_any_needs_two_or_more_calls(tmp_path: Path) -> None:
    from evals.cases import CaseError, load

    one = tmp_path / "one.toml"
    one.write_text('[[case]]\nid = "c"\nsay = ["x"]\nexpect.call_any = ["list_report_types"]\n')
    two = tmp_path / "two.toml"
    two.write_text(
        '[[case]]\nid = "c"\nsay = ["x"]\n'
        'expect.call_any = ["list_report_types", { name = "generate_report", args = { report_type = "ops" } }]\n'
    )

    with pytest.raises(CaseError, match="two or more"):
        load(one)
    (case,) = load(two)
    assert [c.name for c in case.expect.call_any] == ["list_report_types", "generate_report"]
