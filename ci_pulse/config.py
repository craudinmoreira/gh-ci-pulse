"""Per-project configuration (`.ci-pulse.toml`).

A file holds one workflow (top-level `workflow` + `[[jobs]]`) or several
(`[[workflows]]`, each with `file`, `label`, `events`, `sequential` and
`[[workflows.jobs]]`). The other top-level keys apply to every workflow.

Lookup order:
  1. `--config <file>`
  2. `<repo root>/.ci-pulse.toml` (versioned with the project)
  3. `<user config>/gh-ci-pulse/<owner>__<repo>.toml` (personal, leaves the project
     untouched; `~/.config` on Linux/macOS, `%APPDATA%` on Windows)

On top of whichever is found, `<user config>/gh-ci-pulse/<owner>__<repo>.local.toml`
holds the settings saved from the panel (key `s`): only the keys that differ from the
file, applied to every workflow.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from . import _toml as tomllib
from . import paths


@dataclass
class JobSpec:
    name: str
    alias: str


@dataclass
class Config:
    repo: str
    workflow: str
    jobs: list[JobSpec] = field(default_factory=list)
    events: list[str] = field(default_factory=lambda: ["pull_request", "push"])
    linger_minutes: int = 20
    interval_seconds: int = 30
    default_step_seconds: int = 10
    hide_steps: list[str] = field(default_factory=lambda: [r"^Complete job$"])
    runner_strip: list[str] = field(default_factory=list)
    merge_status: bool = True         # PR merge status (conflicts, reviews) under each run
    density: str = "auto"             # layout: auto (by width) | full | compact
    filter: str = "mine"              # whose PRs the panel starts with: mine | all
    blocked_only: bool = False        # the panel starts with only blocked PRs
    columns: int = 0                  # runs side by side: 0 = auto (by width), else 1..4
    profile_runs: int = 50
    profile_path: str | None = None
    source: str | None = None
    label: str | None = None          # short workflow name on screen
    sequential: bool = False          # chained jobs (needs): ETA sums instead of max
    metrics_enabled: bool = True      # the panel records finished runs in the history
    metrics_path: str | None = None   # SQLite database (default: user data folder)
    price_per_hour: float = 0.36      # USD per hosted runner hour, for `usage`
    provider: str = "github"          # github | gitlab (set from the command line)
    file_values: dict = field(default_factory=dict, repr=False)  # OVERRIDE_KEYS before overrides
    overrides_path: str | None = None                            # personal overrides file

    def accepts_event(self, event: str | None) -> bool:
        return "*" in self.events or event in self.events

    def hidden(self, step_name: str) -> bool:
        return any(re.search(p, step_name) for p in self.hide_steps)

    def alias(self, job_name: str) -> str:
        for job in self.jobs:
            if job.name == job_name:
                return job.alias
        return job_name

    def bar_job_names(self) -> list[str]:
        return [j.name for j in self.jobs]

    def resolved_profile_path(self, repo_root: str | None) -> Path:
        if self.profile_path:
            p = Path(self.profile_path).expanduser()
            if not p.is_absolute() and repo_root:
                p = Path(repo_root) / p
            return p
        prefix = "gitlab__" if self.provider == "gitlab" else ""
        return paths.cache_dir() / f"{prefix}{slug(self.repo)}__{slug(self.workflow)}.json"

    def resolved_metrics_path(self) -> Path:
        if self.metrics_path:
            return Path(self.metrics_path).expanduser()
        from .metrics import default_path
        return default_path(self.provider)


def slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "__", value)


def global_config_path(repo: str, provider: str = "github") -> Path:
    prefix = "gitlab__" if provider == "gitlab" else ""
    return paths.config_dir() / f"{prefix}{slug(repo)}.toml"


def find_config(repo: str, repo_root: str | None, explicit: str | None,
                provider: str = "github") -> Path | None:
    candidates = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    if repo_root:
        candidates.append(Path(repo_root) / ".ci-pulse.toml")
    candidates.append(global_config_path(repo, provider))
    for path in candidates:
        if path.is_file():
            return path
    if explicit:
        raise FileNotFoundError(explicit)
    return None


def load(repo: str, repo_root: str | None, explicit: str | None,
         provider: str = "github") -> list[Config]:
    from . import prog
    path = find_config(repo, repo_root, explicit, provider)
    if path is None:
        hint = "" if provider == "gitlab" else " --workflow <file.yml>"
        raise FileNotFoundError(f"no .ci-pulse.toml found. Run `{prog()} init{hint}`.")
    with open(path, "rb") as fh:
        try:
            raw = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"{path}: {exc}") from None
    configs = from_dict_all(raw, repo, str(path))
    file_values = {key: getattr(configs[0], key) for key in OVERRIDE_KEYS}
    over = overrides_file(repo, provider)
    over_raw = {}
    if over.is_file():
        with open(over, "rb") as fh:
            try:
                over_raw = tomllib.load(fh)
            except tomllib.TOMLDecodeError as exc:
                raise ValueError(f"{over}: {exc}") from None
        over_raw = {k: v for k, v in over_raw.items() if k in OVERRIDE_KEYS or k == "metrics"}
        over_raw.get("metrics", {}).pop("path", None)  # only `enabled` is a panel setting
    for cfg in configs:
        cfg.provider = provider
        if over_raw:
            apply_settings(cfg, over_raw, str(over))
        cfg.file_values = dict(file_values)
        cfg.overrides_path = str(over)
    return configs


SHARED_KEYS = ("events", "linger_minutes", "interval_seconds", "default_step_seconds",
               "hide_steps", "runner_strip", "merge_status", "density", "filter",
               "blocked_only", "columns")
DENSITIES = ("auto", "full", "compact")
FILTERS = ("mine", "all")
MAX_COLUMNS = 4
# What the panel's settings can change and save (Config attributes; `metrics_enabled` is
# `[metrics] enabled` in the file).
OVERRIDE_KEYS = ("filter", "blocked_only", "columns", "density", "interval_seconds",
                 "linger_minutes", "merge_status", "default_step_seconds", "hide_steps",
                 "runner_strip", "metrics_enabled")


def overrides_file(repo: str, provider: str = "github") -> Path:
    prefix = "gitlab__" if provider == "gitlab" else ""
    return paths.config_dir() / f"{prefix}{slug(repo)}.local.toml"


def apply_settings(cfg: Config, raw: dict, source: str | None) -> None:
    """Top-level keys of a file (or of an overrides file) onto `cfg`, validated."""
    for key in SHARED_KEYS:
        if key in raw:
            setattr(cfg, key, raw[key])
    if cfg.density not in DENSITIES:
        raise ValueError(f"{source}: density must be one of {', '.join(DENSITIES)}")
    if cfg.filter not in FILTERS:
        raise ValueError(f"{source}: filter must be one of {', '.join(FILTERS)}")
    if cfg.columns == "auto":
        cfg.columns = 0
    if isinstance(cfg.columns, bool) or not isinstance(cfg.columns, int) \
            or not 0 <= cfg.columns <= MAX_COLUMNS:
        raise ValueError(f"{source}: columns must be \"auto\" or 1 to {MAX_COLUMNS}")
    for key in ("interval_seconds", "linger_minutes", "default_step_seconds"):
        value = getattr(cfg, key)
        if isinstance(value, bool) or not isinstance(value, int) or value < (1 if key == "interval_seconds" else 0):
            raise ValueError(f"{source}: {key} must be a whole number of at least "
                             f"{1 if key == 'interval_seconds' else 0}")
    metrics = raw.get("metrics", {})
    if "enabled" in metrics:
        cfg.metrics_enabled = bool(metrics["enabled"])
    if "path" in metrics:
        cfg.metrics_path = metrics["path"] or None
    if "price_per_hour" in metrics:
        price = metrics["price_per_hour"]
        if isinstance(price, bool) or not isinstance(price, (int, float)) or price < 0:
            raise ValueError(f"{source}: metrics.price_per_hour must be a number of at least 0")
        cfg.price_per_hour = float(price)


def write_overrides(path: Path, values: dict) -> None:
    """Writes the panel's saved settings; with nothing left to override, removes the file."""
    if not values:
        if path.is_file():
            path.unlink()
        return

    def value(v):
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (list, tuple)):
            return "[" + ", ".join(_q(x) for x in v) + "]"
        return str(v) if isinstance(v, int) else _q(v)

    lines = ["# ci-pulse: settings saved from the panel (key s), applied on top of the",
             "# configuration file. Delete a line (or the file) to go back to the file's value."]
    for key in OVERRIDE_KEYS:
        if key in values and key != "metrics_enabled":
            v = values[key]
            lines.append(f"{key} = {value('auto' if key == 'columns' and v == 0 else v)}")
    if "metrics_enabled" in values:
        lines += ["", "[metrics]", f"enabled = {value(values['metrics_enabled'])}"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def from_dict_all(raw: dict, repo: str, source: str | None = None) -> list[Config]:
    """Reads both formats and returns one Config per workflow."""
    if "workflows" not in raw:
        return [from_dict(raw, repo, source)]
    shared = {k: v for k, v in raw.items() if k not in ("workflows", "workflow", "jobs")}
    configs = []
    for entry in raw["workflows"]:
        if "file" not in entry:
            raise ValueError(f"{source}: [[workflows]] entry without `file`")
        merged = {**shared, "events": ["*"], **{k: v for k, v in entry.items() if k != "file"},
                  "workflow": entry["file"]}
        if "events" in shared and "events" not in entry:
            merged["events"] = shared["events"]
        configs.append(from_dict(merged, repo, source))
    if not configs:
        raise ValueError(f"{source}: empty [[workflows]]")
    return configs


def from_dict(raw: dict, repo: str, source: str | None = None) -> Config:
    if "workflow" not in raw:
        raise ValueError(f"{source}: missing `workflow`")
    profile = raw.get("profile", {})
    cfg = Config(
        repo=raw.get("repo", repo),
        workflow=raw["workflow"],
        jobs=[JobSpec(j["name"], j.get("alias", j["name"])) for j in raw.get("jobs", [])],
        source=source,
        label=raw.get("label"),
        sequential=bool(raw.get("sequential", False)),
    )
    apply_settings(cfg, raw, source)
    cfg.profile_runs = profile.get("runs", cfg.profile_runs)
    cfg.profile_path = profile.get("path") or None
    return cfg


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_toml(configs: list[Config]) -> str:
    """Writes the file in the [[workflows]] format (top-level settings come from the first)."""
    q = _q
    first = configs[0]
    lines = [
        "# ci-pulse: project configuration",
        f"repo = {q(first.repo)}",
        f"linger_minutes = {first.linger_minutes}            # how long a finished run stays on screen",
        f"interval_seconds = {first.interval_seconds}          # seconds between API polls",
        f"default_step_seconds = {first.default_step_seconds}      # weight of a step with no history",
        f"hide_steps = [{', '.join(q(p) for p in first.hide_steps)}]   # regexes of steps left out of the bar",
        f"runner_strip = [{', '.join(q(p) for p in first.runner_strip)}]   # regexes stripped from runner names",
        f"merge_status = {'true' if first.merge_status else 'false'}   # PR conflicts and reviews under each run",
        f"density = {q(first.density)}   # layout: auto (compact on narrow terminals) | full | compact",
        "",
        "[profile]",
        f"runs = {first.profile_runs}                      # green runs used by `calibrate`",
        "# path = \".ci-pulse.profile.json\"   # uncomment to version the profile in the repo",
        "",
        "[metrics]",
        f"enabled = {'true' if first.metrics_enabled else 'false'}                # the panel records finished runs in the history (SQLite)",
        "# path = \"ci-pulse-metrics.sqlite\"   # default: user data folder",
        "# price_per_hour = 0.36            # USD per hosted runner hour (`usage` report)",
    ]
    for cfg in configs:
        lines += [
            "",
            "# ---------------------------------------------------------------------------",
            "[[workflows]]",
            f"file = {q(cfg.workflow)}            # " + (
                "the project's pipeline" if cfg.provider == "gitlab" else "file in .github/workflows/"),
            f"label = {q(cfg.label or cfg.workflow)}",
            f"events = [{', '.join(q(e) for e in cfg.events)}]   # \"*\" = any event",
            f"sequential = {'true' if cfg.sequential else 'false'}   # jobs chained by needs: ETA adds up",
            "# Jobs shown as bars (in order). The others go on a compact line.",
        ]
        for job in cfg.jobs:
            lines += ["", "[[workflows.jobs]]", f"name = {q(job.name)}", f"alias = {q(job.alias)}"]
    return "\n".join(lines) + "\n"
