"""v2 settings: model roles, commands, limits and timeouts, loaded from factory.toml."""
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path


@dataclass
class ModelRole:
    """One OpenAI-compatible model endpoint; the API key is looked up by name via key_env."""
    base_url: str
    model: str
    key_env: str
    edit_format: str = "diff"
    price_in_per_m: float = 0.0
    price_out_per_m: float = 0.0
    reasoning_tag: str = ""  # tag models wrap inline reasoning in, e.g. "thought" (informational)
    timeout_s: int = 600  # per-request timeout for slow open-weight models


@dataclass
class ReportSettings:
    url: str = ""
    interval_s: int = 180
    team: str = "AutoMind"
    auth_header: str = ""


@dataclass
class InboxSettings:
    poll_url: str = ""  # an http(s) URL polled for change requests (blank: off)


@dataclass
class GitSettings:
    merge_final: bool = True
    use_github_prs: bool = True


@dataclass
class StandardsSettings:
    dir: str = "standards"  # relative to the factory root
    enabled: bool = True


@dataclass
class Limits:
    max_tasks: int = 8
    task_attempts: int = 3
    review_reworks: int = 1
    deadline_minutes: int = 150


@dataclass
class Timeouts:
    install_s: int = 600
    test_s: int = 300
    lint_s: int = 120
    aider_s: int = 600


@dataclass
class Settings:
    models: dict[str, ModelRole] = field(default_factory=dict)
    commands: dict[str, str] = field(default_factory=lambda: {"install": "", "test": "", "lint": ""})
    report: ReportSettings = field(default_factory=ReportSettings)
    inbox: InboxSettings = field(default_factory=InboxSettings)
    git: GitSettings = field(default_factory=GitSettings)
    standards: StandardsSettings = field(default_factory=StandardsSettings)
    limits: Limits = field(default_factory=Limits)
    timeouts: Timeouts = field(default_factory=Timeouts)

    def role(self, name: str) -> ModelRole:
        """The model for a role, falling back to the `default` role."""
        if name in self.models:
            return self.models[name]
        if "default" in self.models:
            return self.models["default"]
        raise KeyError(f"no model configured for role '{name}' (and no [models.default])")


def _build(cls, data: dict):
    """Make a dataclass from a dict, ignoring unknown keys."""
    names = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in data.items() if k in names})


def load_settings(path: Path | None) -> Settings:
    """Read factory.toml. A missing file (or None) gives all defaults and no models."""
    if path is None or not Path(path).exists():
        return Settings()
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    commands = {"install": "", "test": "", "lint": ""}
    commands.update({k: v for k, v in data.get("commands", {}).items() if k in commands})
    return Settings(
        models={name: _build(ModelRole, m) for name, m in data.get("models", {}).items()},
        commands=commands,
        report=_build(ReportSettings, data.get("report", {})),
        inbox=_build(InboxSettings, data.get("inbox", {})),
        git=_build(GitSettings, data.get("git", {})),
        standards=_build(StandardsSettings, data.get("standards", {})),
        limits=_build(Limits, data.get("limits", {})),
        timeouts=_build(Timeouts, data.get("timeouts", {})),
    )
