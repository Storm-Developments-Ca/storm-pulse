"""The README's badges and Integration table state counts. This keeps them true."""

import ast
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / 'README.md').read_text(encoding='utf-8')
PACKAGE = ROOT / 'stormpulse'


def _integrations() -> set[str]:
    """Each Integration the manifest imports, by package name."""
    manifest = PACKAGE / 'agent' / 'integrations_manifest.py'
    tree = ast.parse(manifest.read_text(encoding='utf-8'))
    imports = [node for node in tree.body if isinstance(node, ast.Import)]
    return {alias.name.split('.')[1] for node in imports for alias in node.names}


def _kernel_files() -> set[Path]:
    """Every Python file outside the Integrations (CORE-000: the kernel is the rest)."""
    integrations = _integrations()
    files = {
        p.relative_to(PACKAGE)
        for p in PACKAGE.rglob('*.py')
        if '__pycache__' not in p.parts
    }
    return {p for p in files if p.parts[0] not in integrations}


def _integration_files() -> int:
    files = [p for p in PACKAGE.rglob('*.py') if '__pycache__' not in p.parts]
    return len(files) - len(_kernel_files())


def _runtime_files() -> set[Path]:
    """The kernel files the running agent loads, asked of a fresh interpreter."""
    script = (
        'import importlib, pkgutil, sys, stormpulse.agent as agent\n'
        'for m in pkgutil.iter_modules(agent.__path__):\n'
        '    importlib.import_module(f"stormpulse.agent.{m.name}")\n'
        'for name, module in sys.modules.items():\n'
        '    if name.startswith("stormpulse") and getattr(module, "__file__", None):\n'
        '        print(module.__file__)\n'
    )
    loaded = subprocess.run(
        [sys.executable, '-c', script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    return {
        Path(file).resolve().relative_to(PACKAGE) for file in loaded
    } & _kernel_files()


def _fitness_functions() -> int:
    harness = (ROOT / 'fitness' / '__main__.py').read_text(encoding='utf-8')
    # Function 1 is lint-imports, which the harness does not list.
    return len(re.findall(r'"Function \d+ - ', harness)) + 1


def test_the_badges_match_the_tree() -> None:
    project = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))[
        'project'
    ]
    counts = {
        'runtime_files': len(_runtime_files()),
        'CLI_and_setup_files': len(_kernel_files() - _runtime_files()),
        'integrations': len(_integrations()),
        'integration_files': _integration_files(),
        'fitness_functions': _fitness_functions(),
        'dependencies': len(project['dependencies']),
    }
    for label, count in counts.items():
        assert f'badge/{label}-{count}-' in README, (
            f'the README badge for {label} should say {count}'
        )


def test_the_integration_table_lists_every_integration_and_no_other() -> None:
    rows = set(re.findall(r'^\| `(\w+)` \|', README, re.MULTILINE))
    assert rows == _integrations()


def test_the_agent_loads_no_cli_or_setup_code() -> None:
    runtime = {path.parts[0] for path in _runtime_files()}
    assert 'agent' in runtime
    assert not runtime & {'cli', 'init', 'wizard'}
