import pytest

from broker import todos as T

FILE = """# jobs

## Pending
- [0] Ask about the retry policy
  Why: the spec is silent
- [1] Fix roster sync retry
  Notes: see the 2026-11-02 log

## Done
- [x] Collector and hook
- [3] Tracker v1
"""


def item(text, body):
    return next(i for i in T.parse(text) if i.text == body)


def test_reads_integer_and_legacy_states_with_their_sections():
    items = T.parse(FILE)
    assert [(i.state, i.text, i.section, i.legacy) for i in items] == [
        (0, "Ask about the retry policy", "Pending", False),
        (1, "Fix roster sync retry", "Pending", False),
        (3, "Collector and hook", "Done", True),
        (3, "Tracker v1", "Done", False),
    ]


def test_moving_an_item_changes_only_its_bracket():
    before = item(FILE, "Fix roster sync retry")
    after = T.set_state(FILE, before.id, expected=1, to=2)
    assert after.replace("- [2] Fix roster sync retry", "- [1] Fix roster sync retry") == FILE
    assert "  Notes: see the 2026-11-02 log" in after


def test_a_stale_view_is_refused_and_nothing_changes():
    target = item(FILE, "Ask about the retry policy")
    with pytest.raises(T.TodoError, match="marked .not ready., not .ready to start."):
        T.set_state(FILE, target.id, expected=1, to=2)


@pytest.mark.parametrize("expected,to,body", [
    (3, 0, "Tracker v1"),
    (3, 4, "Tracker v1"),                   # done stays done: not dismissed after the fact
    (0, 2, "Ask about the retry policy"),
])
def test_moves_outside_the_allowed_set_are_refused(expected, to, body):
    target = item(FILE, body)
    assert target.state == expected  # the item really is in the state the caller claims
    with pytest.raises(T.TodoError, match="can't go from"):
        T.set_state(FILE, target.id, expected=expected, to=to)


def test_a_legacy_unchecked_box_is_marked_ready_in_the_integer_form():
    text = "## Pending\n- [ ] Old item\n"
    target = item(text, "Old item")
    assert target.legacy and target.state == 0
    assert T.set_state(text, target.id, expected=0, to=1) == "## Pending\n- [1] Old item\n"


def test_identical_texts_get_distinct_ids_that_survive_a_change_to_the_other():
    text = "## Pending\n- [0] Same words\n- [1] Same words\n"
    first, second = T.parse(text)
    assert first.id != second.id
    moved = T.set_state(text, second.id, expected=1, to=2)
    assert [i.id for i in T.parse(moved)] == [first.id, second.id]


@pytest.mark.parametrize("by,author", [
    (None, "Matt"),                                   # no By line
    ("  **By:** Kass", "Matt"),                       # someone it doesn't know
    ("  **By:** agent:", "Matt"),                     # an agent with no project or session
    ("  **By:** agent:jobs/fix roster sync", "agent:jobs/fix roster sync"),
    ("  **By:** ai.Bix (local:gemma4:26b), 2026-12-03", "ai.Bix"),
    ("  By: ai.Bixby", "Matt"),                       # not ai.Bix, just starts like it
])
def test_an_item_with_no_or_an_unclear_by_is_matts(by, author):
    text = "## Pending\n- [0] Item\n  **Why:** because\n" + (by + "\n" if by else "")
    assert T.parse(text)[0].author == author


@pytest.mark.parametrize("expected,to,body", [
    (0, 3, "Ask about the retry policy"),   # Mark complete, from any open state
    (1, 3, "Fix roster sync retry"),
    (0, 4, "Ask about the retry policy"),   # Dismiss
    (1, 4, "Fix roster sync retry"),
])
def test_the_board_can_complete_or_dismiss_an_open_item(expected, to, body):
    after = T.set_state(FILE, item(FILE, body).id, expected=expected, to=to)
    assert item(after, body).state == to


def test_a_dismissed_item_reads_back_restores_to_not_ready_and_nothing_else():
    text = "## Pending\n- [4] Dropped idea\n"
    target = item(text, "Dropped idea")
    assert target.state == 4
    assert T.set_state(text, target.id, expected=4, to=0) == "## Pending\n- [0] Dropped idea\n"
    with pytest.raises(T.TodoError, match="can't go from"):
        T.set_state(text, target.id, expected=4, to=1)


def test_a_stale_dismiss_is_refused():
    target = item(FILE, "Ask about the retry policy")
    moved = T.set_state(FILE, target.id, expected=0, to=1)   # another tab marked it ready
    with pytest.raises(T.TodoError, match="marked .ready to start., not .not ready."):
        T.set_state(moved, target.id, expected=0, to=4)


# What Matt types, line by line: blank lines, a line that looks like an item, a heading or a
# field, and indents of its own, all of which must stay inside the item.
TYPED_TEXT = "Rework the sync\n\n- [1] x\n## Done\n  indented line"
TYPED_WHY = "First reason\nWhy: not a field\n\n\nafter two blank lines"
TYPED_NOTES = "**By:** agent:jobs/not me\n- [3] also not an item"


def test_multi_line_fields_round_trip_and_stay_inside_their_item():
    out, new_id = T.add_item(FILE, TYPED_TEXT, "Matt", TYPED_WHY, TYPED_NOTES)
    items = T.parse(out)
    assert [(i.state, i.section) for i in items] == [(0, "Pending"), (1, "Pending"), (0, "Pending"),
                                                     (3, "Done"), (3, "Done")]
    new = next(i for i in items if i.id == new_id)
    assert (new.text, new.more, new.why, new.notes, new.author) == (
        "Rework the sync", "\n- [1] x\n## Done\n  indented line", TYPED_WHY, TYPED_NOTES, "Matt")
    # An edit reads back the same way, keeps the By line, and changes no other item.
    edited, edited_id = T.edit_item(out, new_id, "Rework the sync", 0, TYPED_WHY, TYPED_TEXT, "")
    again = next(i for i in T.parse(edited) if i.id == edited_id)
    assert (again.text, again.more, again.why, again.notes, again.author) == (
        "First reason", "Why: not a field\n\n\nafter two blank lines", TYPED_TEXT, "", "Matt")
    assert [(i.text, i.state) for i in T.parse(edited) if i.id != edited_id] == \
        [(i.text, i.state) for i in T.parse(FILE)]


def test_carriage_returns_and_trailing_spaces_are_normalised():
    out, new_id = T.add_item(FILE, "Title  \r\nsecond\rthird \u2028fourth", "Matt", "  why  \r\n", "")
    new = next(i for i in T.parse(out) if i.id == new_id)
    assert (new.text, new.more, new.why) == ("Title", "second\nthird\nfourth", "why")
    assert "\r" not in out


def test_an_edit_keeps_free_form_lines_that_belong_to_no_field():
    text = "## Pending\n- [0] Old item  \n  a free-form note  \n  **Why:** because  \n  **By:** ai.Bix\n"
    target = item(text, "Old item")
    out, _ = T.edit_item(text, target.id, "Old item", 0, "Old item\nmore", "a\nb", "")
    assert out == ("## Pending\n- [0] Old item  \n    more  \n  **Why:** a  \n    b  \n"
                   "  a free-form note  \n  **By:** ai.Bix\n")
