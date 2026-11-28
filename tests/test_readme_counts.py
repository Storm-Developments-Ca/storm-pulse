"""The README's badges and Integration table state counts. This keeps them true."""

import ast
import re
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


def _files(*, kernel: bool) -> int:
    """Python files in the kernel, or in the Integrations (CORE-000: the kernel is the rest)."""
    integrations = _integrations()
    files = [p for p in PACKAGE.rglob('*.py') if '__pycache__' not in p.parts]
    return sum(
        (p.relative_to(PACKAGE).parts[0] in integrations) != kernel for p in files
    )


def _fitness_functions() -> int:
    harness = (ROOT / 'fitness' / '__main__.py').read_text(encoding='utf-8')
    # Function 1 is lint-imports, which the harness does not list.
    return len(re.findall(r'"Function \d+ - ', harness)) + 1


def test_the_badges_match_the_tree() -> None:
    project = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))[
        'project'
    ]
    counts = {
        'kernel_files': _files(kernel=True),
        'integrations': len(_integrations()),
        'integration_files': _files(kernel=False),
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


def test_every_file_is_kernel_or_integration() -> None:
    files = [p for p in PACKAGE.rglob('*.py') if '__pycache__' not in p.parts]
    assert _files(kernel=True) + _files(kernel=False) == len(files)
    assert _files(kernel=False) > 0
