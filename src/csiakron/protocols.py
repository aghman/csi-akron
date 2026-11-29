"""Experiment protocols: scripted sessions with automatic ground-truth labels.

A protocol TOML lists steps; each step has instructions for the person in the yard, an
optional label (written as label start/stop events), and a duration (0 = wait for the
operator to press Next). ``repeat`` + ``rest_s`` expand into repetitions separated by
rest steps labeled ``rest_label`` (default "empty").

    name = "Person walks"
    [[steps]]
    name = "Cross N2-N3 at the midpoint"
    label = "person"
    note = "cross N2-N3 mid"
    duration_s = 15
    repeat = 5
    rest_s = 20
    instructions = "Walk at normal pace across the N2-N3 link, then leave the yard."
"""

from __future__ import annotations

import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable


@dataclass
class Step:
    name: str
    instructions: str = ""
    label: str = ""
    note: str = ""
    duration_s: float = 0.0  # 0 = manual (operator presses Next)


@dataclass
class Protocol:
    name: str
    description: str = ""
    steps: list[Step] = field(default_factory=list)
    path: str = ""

    @property
    def total_s(self) -> float:
        return sum(s.duration_s for s in self.steps)


def load_protocol(path: str | Path) -> Protocol:
    p = Path(path)
    with p.open("rb") as fh:
        raw = tomllib.load(fh)
    steps: list[Step] = []
    for i, st in enumerate(raw.get("steps", [])):
        known = {"name", "instructions", "label", "note", "duration_s", "repeat", "rest_s", "rest_label",
                 "rest_instructions"}
        unknown = set(st) - known
        if unknown:
            raise ValueError(f"{p.name} step {i + 1}: unknown keys {sorted(unknown)}")
        rep = int(st.get("repeat", 1))
        for r in range(rep):
            suffix = f" ({r + 1}/{rep})" if rep > 1 else ""
            steps.append(Step(st["name"] + suffix, st.get("instructions", ""), st.get("label", ""),
                              st.get("note", ""), float(st.get("duration_s", 0))))
            if st.get("rest_s") and r < rep - 1:
                steps.append(Step("Rest" + suffix, st.get("rest_instructions", "Leave the sensing area and stand still."),
                                  st.get("rest_label", "empty"), "rest", float(st["rest_s"])))
    return Protocol(raw.get("name", p.stem), raw.get("description", ""), steps, str(p))


def list_protocols(root: str | Path) -> list[dict]:
    out = []
    for p in sorted(Path(root).glob("*.toml")):
        try:
            pr = load_protocol(p)
            out.append({"path": str(p), "file": p.name, "name": pr.name, "description": pr.description,
                        "steps": len(pr.steps), "total_s": pr.total_s})
        except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
            out.append({"path": str(p), "file": p.name, "error": str(e)})
    return out


LabelFn = Callable[..., None]


class ProtocolRunner:
    """State machine driven by ``tick(now)``; callbacks write label/marker events."""

    def __init__(self, on_label: LabelFn, on_marker: Callable[[str], None]):
        self.on_label = on_label
        self.on_marker = on_marker
        self.protocol: Protocol | None = None
        self.index = -1
        self.step_started: float | None = None
        self.state = "idle"  # idle | loaded | running | done | aborted

    def load(self, path: str | Path) -> Protocol:
        if self.state == "running":
            raise RuntimeError("a protocol is running; abort it first")
        self.protocol = load_protocol(path)
        self.index = -1
        self.state = "loaded"
        return self.protocol

    def _begin(self, i: int, now: float) -> None:
        self.index = i
        self.step_started = now
        st = self.protocol.steps[i]
        self.on_marker(f"protocol '{self.protocol.name}' step {i + 1}/{len(self.protocol.steps)}: {st.name}")
        if st.label:
            self.on_label(st.label, "start", st.note or st.name, source="protocol", actor="protocol")

    def _end_current(self, now: float) -> None:
        if self.protocol and 0 <= self.index < len(self.protocol.steps):
            st = self.protocol.steps[self.index]
            if st.label:
                self.on_label(st.label, "stop", st.note or st.name, source="protocol", actor="protocol")

    def start(self, now: float | None = None) -> None:
        if self.protocol is None:
            raise RuntimeError("no protocol loaded")
        now = time.time() if now is None else now
        self.state = "running"
        self.on_marker(f"protocol '{self.protocol.name}' started")
        self._begin(0, now)

    def next(self, now: float | None = None) -> None:
        if self.state != "running":
            return
        now = time.time() if now is None else now
        self._end_current(now)
        if self.index + 1 >= len(self.protocol.steps):
            self.state = "done"
            self.on_marker(f"protocol '{self.protocol.name}' finished")
            return
        self._begin(self.index + 1, now)

    def abort(self, now: float | None = None) -> None:
        if self.state != "running":
            return
        now = time.time() if now is None else now
        self._end_current(now)
        self.state = "aborted"
        self.on_marker(f"protocol '{self.protocol.name}' aborted at step {self.index + 1}")

    def tick(self, now: float) -> None:
        if self.state != "running":
            return
        st = self.protocol.steps[self.index]
        if st.duration_s > 0 and now - self.step_started >= st.duration_s:
            self.next(now)

    def status(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        if self.protocol is None:
            return {"state": self.state}
        d = {"state": self.state, "name": self.protocol.name, "path": self.protocol.path,
             "n_steps": len(self.protocol.steps), "index": self.index}
        if self.state == "running":
            st = self.protocol.steps[self.index]
            d.update(step=st.name, instructions=st.instructions, label=st.label, duration_s=st.duration_s,
                     elapsed_s=round(now - self.step_started, 1),
                     remaining_s=round(max(st.duration_s - (now - self.step_started), 0), 1) if st.duration_s else None,
                     next=self.protocol.steps[self.index + 1].name if self.index + 1 < len(self.protocol.steps) else None)
        return d
