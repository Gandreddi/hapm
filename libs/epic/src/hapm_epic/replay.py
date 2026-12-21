"""Replay finished epics: does the ContextAgent find the files that were really changed?

Nothing is handed to DevAgent. Put real finished epics into your own file before trusting any number: the committed
epics and repositories are made up, so their scores only show that the measurement works.
"""

from dataclasses import dataclass
from pathlib import Path

import yaml
from hapm_archnfr.model import ROOT, Strict, write_text
from hapm_archnfr.runlog import RunLog
from pydantic import Field

from hapm_epic import context
from hapm_epic.model import EpicSettings, EpicState
from hapm_epic.planner import find_intent
from hapm_epic.vocab import Vocabulary

DEFAULT = "tests/fixtures/epic/history.yaml"


class PastEpic(Strict):
    id: str
    text: str
    changed: list[str] = Field(min_length=1)  # "<repository>/<file>" of every production file the real fix changed


class History(Strict):
    repos_file: str
    elk_path: str | None = None
    made_up: bool = False
    epics: list[PastEpic] = Field(min_length=1)


@dataclass
class Score:
    epic: PastEpic
    found: set[str]

    @property
    def hits(self) -> set[str]:
        return self.found & set(self.epic.changed)

    @property
    def precision(self) -> float:
        return len(self.hits) / len(self.found) if self.found else 0.0

    @property
    def recall(self) -> float:
        return len(self.hits) / len(set(self.epic.changed))


def load_history(path: Path) -> History:
    return History.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def replay(history: History, settings: EpicSettings, vocab: Vocabulary) -> list[Score]:
    elk = settings.elk.model_copy(update={"path": history.elk_path}) if history.elk_path else settings.elk
    settings = settings.model_copy(update={"repos_file": history.repos_file, "elk": elk})
    log = RunLog(settings.out / "epics", "replay")
    world, links = None, None
    scores = []
    for past in history.epics:
        state = EpicState(epic_id=past.id, epic_text=past.text, intent=find_intent(past.text))
        if world is None or links is not None:  # a short list is read once, a long one is searched for every epic
            world, links = context.read_for(state, vocab, settings, log)
        context.build(state, world, vocab, settings, links=links)
        scores.append(Score(past, {f"{t.repo}/{t.file}" for t in state.impact}))
    return scores


def report(history: History, scores: list[Score], settings: EpicSettings, vocab: Vocabulary) -> str:
    found = sum(len(s.found) for s in scores)
    real = sum(len(set(s.epic.changed)) for s in scores)
    hits = sum(len(s.hits) for s in scores)
    precision, recall = hits / found if found else 0.0, hits / real
    lines = ["# ContextAgent evaluation", ""]
    if history.made_up:
        lines += ["**These epics, fixes and repositories are made up. The scores show that the measurement works, not how good the agent is on your code.**", ""]  # fmt: skip
    lines += [f"Vocabulary {vocab.version}. Files are compared, not lines.", ""]
    lines += ["| Epic | Found | Really changed | Precision | Recall | Missed | Found but not changed |", "|---|---|---|---|---|---|---|"]  # fmt: skip
    for s in scores:
        missed, extra = sorted(set(s.epic.changed) - s.found), sorted(s.found - set(s.epic.changed))
        lines.append(f"| {s.epic.id} | {len(s.found)} | {len(set(s.epic.changed))} | {s.precision:.0%} | {s.recall:.0%} | {', '.join(missed) or 'none'} | {', '.join(extra) or 'none'} |")  # fmt: skip
    lines += [
        "",
        "| Measure | Result | Target (an owner has to confirm it) |",
        "|---|---|---|",
        f"| Precision of the places found | {precision:.0%} | at least 70% |",
        f"| Recall against the files of the real fixes | {recall:.0%} | at least 70% |",
        "| DevAgent tokens per task, with and without a pack | not measured: needs a real model | lower |",
        "| Time from the epic to the first draft pull request | not measured on real work: see each run report | lower |",
        "| Runs that had to search again | not measured on real work: see each run report | at most 20% |",
        "| Accepted pull requests per risk tier | not measured: needs real reviews | higher |",
        "| Contract breaks that reach a review | not measured on real work | 0 |",
        "",
    ]
    text = "\n".join(lines)
    write_text(settings.out / "reports" / "context_agent_eval.md", text)
    return text


def history_path(value: str) -> Path:
    return Path(value) if Path(value).is_absolute() else ROOT / value
