import sys
from pathlib import Path

import pytest
import yaml
from hapm_epic.model import EpicSettings

sys.path.insert(0, str(Path(__file__).parent))
ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> EpicSettings:
    """Example settings with all tiers enabled and an own workspace."""
    data = yaml.safe_load((ROOT / "config" / "epic.example.yaml").read_text(encoding="utf-8"))
    data |= {"workspace": str(tmp_path / "ws"), "enabled_tiers": ["low", "medium", "high"]}
    made = EpicSettings.model_validate(data)
    monkeypatch.setattr("hapm_epic.agent_steps.load_epic_settings", lambda: made)
    monkeypatch.setattr("hapm_developer.epic_pack.load_epic_settings", lambda: made)
    monkeypatch.setenv("USE_CONTEXT_PACK", "true")
    return made
