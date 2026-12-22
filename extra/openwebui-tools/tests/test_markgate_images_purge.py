"""markgate_images_purge.py against open-webui's tables in a real database (see conftest.py)."""

import asyncio
import time

import pytest
from conftest import STATE, HTTPException, load

p = load("markgate_images_purge.py")

DAY = 86400
ADMIN = {"id": "admin", "role": "admin"}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("purge", (30, False)),
        ("purge 7", (7, False)),
        ("PURGE 7 days", (7, False)),
        ("purge 1,5 j", (1.5, False)),
        ("purge 0 dry-run", (0, True)),
        ("dry run", (30, True)),
        ("hello", None),
        ("purge everything now", None),
    ],
)
def test_parse_command(text, expected):
    assert p.parse_command(text, 30) == expected


@pytest.fixture
def images(owui):
    """Two old images of the tool, one recent, one old file of something else."""
    now = int(time.time())
    owui.add_file(
        "old1",
        "markgate-image-" + "a" * 16 + ".jpg",
        meta={"size": 1000},
        created_at=now - 40 * DAY,
    )
    owui.add_file(
        "old2",
        "markgate-image-" + "b" * 16 + ".png",
        meta={"size": 2000},
        created_at=now - 35 * DAY,
    )
    owui.add_file(
        "new",
        "markgate-image-" + "c" * 16 + ".jpg",
        meta={"size": 4000},
        created_at=now - 2 * DAY,
    )
    owui.add_file(
        "other", "generated-image.jpg", meta={"size": 8000}, created_at=now - 90 * DAY
    )
    owui.add_to_chat("c1", "old1")
    return owui


def run_pipe(text, user=ADMIN, task=None, valves=None):
    pipe = p.Pipe()
    for k, v in (valves or {}).items():
        setattr(pipe.valves, k, v)
    body = {"messages": [{"role": "user", "content": text}]}
    return asyncio.run(pipe.pipe(body, __user__=user, __request__=None, __task__=task))


def test_candidates_are_the_old_images_of_the_tool_oldest_first(images):
    assert asyncio.run(p.candidates(30)) == [("old1", 1000), ("old2", 2000)]
    assert [f for f, _ in asyncio.run(p.candidates(0))] == ["old1", "old2", "new"]


def test_purge_deletes_them_through_open_webui(images):
    report = run_pipe("purge")
    assert set(images.files()) == {"new", "other"}
    assert "2 image(s) older than 30 day(s) deleted, 0.0 MB." in report


def test_dry_run_deletes_nothing(images):
    report = run_pipe("purge 0 dry-run")
    assert len(images.files()) == 4
    assert "dry run" in report and "3 image(s) of any age to delete" in report


def test_a_file_deleted_meanwhile_is_skipped_and_errors_are_counted(images):
    STATE.delete_errors["old1"] = HTTPException(404, "gone")
    STATE.delete_errors["old2"] = HTTPException(500, "storage error")
    report = run_pipe("purge")
    assert "0 image(s)" in report and "1 error(s)" in report


def test_only_an_admin_and_never_for_a_background_task(images):
    assert "Only an admin" in run_pipe("purge", user={"id": "u1", "role": "user"})
    assert run_pipe("purge", task="title_generation") == "MarkGate images purge"
    assert len(images.files()) == 4


def test_any_other_message_shows_the_usage(images):
    assert run_pipe("hello", valves={"retention_days": 14}).startswith(
        'Send "purge" (images older than 14 days)'
    )
