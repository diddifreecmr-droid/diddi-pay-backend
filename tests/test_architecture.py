"""Architecture guard (standard section 9). Static: reads files only, needs no Postgres/Redis/network.

Today's violations are listed once in `tests/architecture_baseline.txt` (one `rule path` per line).
The test fails on a NEW violation, and also when a baseline line is no longer a violation, so the
list can only get shorter.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "payfund_app"
BASELINE_FILE = Path(__file__).resolve().parent / "architecture_baseline.txt"

MAX_LINES = 800
FORBIDDEN_IN_DOMAIN = (
    "sqlalchemy",
    "redis",
    "httpx",
    "requests",
    "fastapi",
    "psycopg",
    "pydantic_settings",
    "payfund_app.core.config",
    "payfund_app.core.database",
    "payfund_app.core.security",
)
# Standard section 10 (ticket 176): domain and application never read headers, ContextVars
# or OpenTelemetry. Correlation lives in core/observability and infra adapters.
TELEMETRY_MODULES = ("opentelemetry", "contextvars", "payfund_app.core.observability")
SETTINGS_MODULE = "payfund_app.core.config"
SETTINGS_ALLOWED_LAYERS = {"core", "infra", "presentation", "ops"}


def _py_files() -> list[Path]:
    return sorted(p for p in PKG.rglob("*.py") if "__pycache__" not in p.parts)


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _imports(path: Path) -> set[str]:
    """Absolute dotted names imported by a file (both `import a.b` and `from a.b import c`)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def _is_under(name: str, prefix: str) -> bool:
    return name == prefix or name.startswith(prefix + ".")


def _parts(path: Path) -> tuple[str, ...]:
    return path.relative_to(PKG).parts


def _module_layer(path: Path) -> tuple[str | None, str | None]:
    """(module, layer) for payfund_app/modules/<module>/<layer>/..., else (None, None)."""
    parts = _parts(path)
    if len(parts) >= 3 and parts[0] == "modules":
        return parts[1], parts[2]
    # Standard section 9, rules 14/15 (ticket 210): shared technical code lives in
    # shared_kernel/infra/ and counts as an infrastructure layer.
    if len(parts) >= 3 and parts[0] == "shared_kernel" and parts[1] == "infra":
        return "shared_kernel", "infra"
    return None, None


def _imports_layer(imports: set[str], layer: str) -> bool:
    for name in imports:
        parts = name.split(".")
        if len(parts) >= 4 and parts[:2] == ["payfund_app", "modules"] and parts[3] == layer:
            return True
    return False


def _is_settings_reader(imports: set[str]) -> bool:
    return any(_is_under(name, SETTINGS_MODULE) for name in imports)


def collect_violations() -> set[str]:
    violations: set[str] = set()
    for path in _py_files():
        rel = _rel(path)
        _module, layer = _module_layer(path)
        top = _parts(path)[0]
        imports = _imports(path)

        if layer == "domain" and any(
            _is_under(name, banned) for name in imports for banned in FORBIDDEN_IN_DOMAIN
        ):
            violations.add(f"domain-imports-framework {rel}")
        if layer == "application" and (
            _imports_layer(imports, "infra") or _imports_layer(imports, "presentation")
        ):
            violations.add(f"application-imports-infra-or-presentation {rel}")
        if layer in {"domain", "application"} and any(
            _is_under(name, banned) for name in imports for banned in TELEMETRY_MODULES
        ):
            violations.add(f"{layer}-reads-telemetry {rel}")
        if (
            top == "shared_kernel"
            and layer != "infra"
            and any(_is_under(name, banned) for name in imports for banned in FORBIDDEN_IN_DOMAIN)
        ):
            violations.add(f"shared-kernel-imports-technology {rel}")
        if layer == "infra" and _imports_layer(imports, "presentation"):
            violations.add(f"infra-imports-presentation {rel}")
        if _is_settings_reader(imports):
            allowed_top = top in SETTINGS_ALLOWED_LAYERS or rel == "payfund_app/main.py"
            allowed = allowed_top or layer in SETTINGS_ALLOWED_LAYERS
            if not allowed:
                violations.add(f"settings-read-outside-allowed-layers {rel}")
        if len(path.read_text(encoding="utf-8").splitlines()) > MAX_LINES:
            violations.add(f"file-over-{MAX_LINES}-lines {rel}")
    return violations


def read_baseline() -> set[str]:
    lines = BASELINE_FILE.read_text(encoding="utf-8").splitlines()
    return {line.strip() for line in lines if line.strip() and not line.startswith("#")}


def test_no_new_architecture_violation() -> None:
    new = sorted(collect_violations() - read_baseline())
    assert not new, (
        "New architecture violation(s) (standard section 9). Fix the code; do not add to the "
        "baseline:\n" + "\n".join(new)
    )


def test_baseline_has_no_stale_line() -> None:
    stale = sorted(read_baseline() - collect_violations())
    assert not stale, (
        "These baseline lines are no longer violations. Remove them from "
        "tests/architecture_baseline.txt:\n" + "\n".join(stale)
    )
