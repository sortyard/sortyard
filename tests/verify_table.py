"""The item state table shipped before SY-DEC-043 (`item_states_verify.toml`): a fix
goes back to checking, then to a verify round of the recorded findings. The one-pass workflow
replaced it as the shipped default; the workflow tests that exercise verify rounds, the
no-progress stop and the version replays run on this table, passed to the workflow explicitly
as an adopted table would be."""

from __future__ import annotations

import functools
import pathlib

from sortyard.kernel.states import StateTable, load

PATH = pathlib.Path(__file__).resolve().parent / "item_states_verify.toml"


@functools.cache
def verify_table_text() -> str:
    return PATH.read_text()


def verify_table() -> StateTable:
    return load(verify_table_text())
