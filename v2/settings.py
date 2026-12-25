"""v2 settings: model roles, commands, limits and timeouts, loaded from factory.toml."""
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Callable

ROLES = ("scout", "planner", "coder", "reviewer")  # the model roles a run uses
DEFAULT_TIMEOUT_S = 600  # per model request, unless a provider sets timeout_s
# Output cap per request, unless a provider or role sets max_tokens. Reasoning models spend the same budget on
# their reasoning, so much lower values cut good replies; without any cap a runaway reply costs 131k tokens.
CODER_MAX_TOKENS = 32_000
DEFAULT_MAX_TOKENS = 16_000


@dataclass
class ModelRole:
    """One OpenAI-compatible model endpoint; the API key is looked up by name via key_env."""
    base_url: str
    model: str
    key_env: str
    edit_format: str = "diff"
    price_in_per_m: float = 0.0
    price_out_per_m: float = 0.0
    reasoning_tag: str = ""  # tag models wrap inline reasoning in, e.g. "thought" (Aider removes it)
    timeout_s: int = DEFAULT_TIMEOUT_S  # per-request timeout (raise it for slow open-weight models)
    cooldown_s: int = 300  # after 5xx/timeouts persist, the provider is tried again after this (quota: own rules)
    name: str = ""  # provider name shown in events: the [providers.<name>] key, or the role for inline configs
    max_tokens: int | None = None  # output cap per request; 0: send none; None (not set): the role's default

    def output_cap(self, role: str) -> int:
        """The output cap for one of `role`'s requests to this provider; 0 means none is sent."""
        if self.max_tokens is None:
            return CODER_MAX_TOKENS if role == "coder" else DEFAULT_MAX_TOKENS
        return max(self.max_tokens, 0)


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
    squash: bool = True  # merge a pull request as one commit
    wait_for_checks: bool = True  # merge only once the pull request's CI checks have finished
    checks_timeout_s: int = 900  # the longest wait for those checks


@dataclass
class StandardsSettings:
    dir: str = "standards"  # relative to the factory root
    enabled: bool = True


@dataclass
class NpmSettings:
    """A private npm registry for one package scope (e.g. scope = "@acme", registry = "https://npm.example.com/").
    The project gets the scope line in its `.npmrc`; the personal token stays in ~/.npmrc."""
    scope: str = ""
    registry: str = ""


@dataclass
class Limits:
    max_tasks: int = 8
    task_attempts: int = 3
    review_reworks: int = 2
    deadline_minutes: int = 150


@dataclass
class Timeouts:
    install_s: int = 600
    test_s: int = 300
    lint_s: int = 120
    aider_s: int = 600  # one Aider run; raised to the coder's request timeout (whole failover chain) + 120 s


@dataclass
class Settings:
    models: dict[str, ModelRole] = field(default_factory=dict)  # role -> its primary provider
    providers: dict[str, ModelRole] = field(default_factory=dict)  # named [providers.*] blocks
    fallbacks: dict[str, list[str]] = field(default_factory=dict)  # role -> ordered backup provider names
    commands: dict[str, str] = field(default_factory=lambda: {"install": "", "test": "", "lint": ""})
    report: ReportSettings = field(default_factory=ReportSettings)
    inbox: InboxSettings = field(default_factory=InboxSettings)
    git: GitSettings = field(default_factory=GitSettings)
    standards: StandardsSettings = field(default_factory=StandardsSettings)
    npm: NpmSettings = field(default_factory=NpmSettings)
    limits: Limits = field(default_factory=Limits)
    timeouts: Timeouts = field(default_factory=Timeouts)

    def role(self, name: str) -> ModelRole:
        """The model for a role, falling back to the `default` role."""
        if name in self.models:
            return self.models[name]
        if "default" in self.models:
            return self.models["default"]
        raise KeyError(f"no model configured for role '{name}' (and no [models.default])")

    def prices_for(self, role: str, provider: str | None = None) -> ModelRole | None:
        """Where a call's prices come from: the role's own settings when its primary answered (so role
        overrides win), else the named provider; None when neither is configured."""
        try:
            primary = self.role(role)
        except KeyError:
            primary = None
        if provider and (primary is None or primary.name != provider):
            return self.providers.get(provider, primary)
        return primary

    def chain(self, name: str, key_lookup: Callable[[str], str | None] | None = None) -> list[ModelRole]:
        """The role's primary provider followed by its fallbacks, in order.

        With `key_lookup`, fallbacks whose key env var is not set are left out (the primary never is:
        a missing primary key is reported before the run starts).
        """
        primary = self.role(name)
        chain = [primary]
        for backup in self.fallbacks.get(name if name in self.models else "default", []):
            provider = self.providers[backup]
            if provider.name in {p.name for p in chain}:
                continue
            if key_lookup is not None and not key_lookup(provider.key_env):
                continue
            chain.append(provider)
        return chain


def _build(cls, data: dict):
    """Make a dataclass from a dict, ignoring unknown keys."""
    names = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in data.items() if k in names})


def _role_model(role: str, table: dict, providers: dict[str, ModelRole]) -> ModelRole:
    """A [models.<role>] table: either inline fields, or `provider = "<name>"` plus optional overrides."""
    own = {k: v for k, v in table.items() if k not in ("provider", "fallbacks")}
    base = table.get("provider")
    if base is None:
        return _build(ModelRole, {"name": role, **own})
    if base not in providers:
        raise ValueError(f"[models.{role}] provider '{base}' is not defined in a [providers.{base}] block")
    return _build(ModelRole, {**asdict(providers[base]), **own, "name": base})


def load_settings(path: Path | None) -> Settings:
    """Read factory.toml. A missing file (or None) gives all defaults and no models."""
    if path is None or not Path(path).exists():
        return Settings()
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    commands = {"install": "", "test": "", "lint": ""}
    commands.update({k: v for k, v in data.get("commands", {}).items() if k in commands})
    providers = {name: _build(ModelRole, {**p, "name": name}) for name, p in data.get("providers", {}).items()}
    models, fallbacks = {}, {}
    for role, table in data.get("models", {}).items():
        models[role] = _role_model(role, table, providers)
        fallbacks[role] = list(table.get("fallbacks", []))
        unknown = [n for n in fallbacks[role] if n not in providers]
        if unknown:
            raise ValueError(f"[models.{role}] fallbacks name unknown providers: {', '.join(unknown)}")
    return Settings(
        models=models,
        providers=providers,
        fallbacks=fallbacks,
        commands=commands,
        report=_build(ReportSettings, data.get("report", {})),
        inbox=_build(InboxSettings, data.get("inbox", {})),
        git=_build(GitSettings, data.get("git", {})),
        standards=_build(StandardsSettings, data.get("standards", {})),
        npm=_build(NpmSettings, data.get("npm", {})),
        limits=_build(Limits, data.get("limits", {})),
        timeouts=_build(Timeouts, data.get("timeouts", {})),
    )
