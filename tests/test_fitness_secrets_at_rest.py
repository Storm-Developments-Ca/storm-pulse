"""Function 23 (secrets never at rest) catches each drift it exists for."""

from __future__ import annotations

from pathlib import Path

import pytest

from fitness.secrets_at_rest import check_secrets_at_rest


def _tree(tmp_path: Path, source: str) -> Path:
    pkg = tmp_path / "stormpulse"
    pkg.mkdir(exist_ok=True)
    (pkg / "mod.py").write_text(source, encoding="utf-8")
    return pkg


def _flags(tmp_path: Path, line: str) -> bool:
    return bool(check_secrets_at_rest(_tree(tmp_path, f"def f():\n    {line}\n")))


def test_live_agent_is_clean() -> None:
    assert check_secrets_at_rest() == []


def test_a_logged_secret_fails_naming_the_line_and_the_value(tmp_path: Path) -> None:
    root = _tree(tmp_path, "def f(new_secret):\n    logger.info('%s', new_secret)\n")
    assert check_secrets_at_rest(root) == [
        "stormpulse/mod.py:2 log names 'new_secret': a secret is delivered, "
        "never logged or written to disk"
    ]


@pytest.mark.parametrize(
    "line",
    [
        "logger.debug('%s', info.get('secretAccessKey'))",
        "logger.warning('%s', params['secret_access_key'])",
        "logger.error(f'key {state.new_key_secret}')",
        "log.info('%s', admin_token)",
        "agent.pulse_logger.info('%s', password)",
        "logger.log(10, '%s', credential)",
        "logger.info('minted', extra={'key': new_secret})",
    ],
)
def test_a_secret_shaped_name_or_key_in_a_log_call_fails(
    tmp_path: Path, line: str
) -> None:
    assert _flags(tmp_path, line)


@pytest.mark.parametrize(
    "line",
    [
        "logger.debug('held %s', envelope)",
        "logger.info('%s', envelope.to_json())",
        "logger.info('%s', json.dumps(payload))",
        "logger.info('%s', asdict(result))",
        "logger.info(f'got {answer}')",
        "logger.warning('%s', params)",
        "logger.debug('%s', repr(job.params))",
    ],
)
def test_a_whole_answer_in_a_log_call_fails(tmp_path: Path, line: str) -> None:
    assert _flags(tmp_path, line)


@pytest.mark.parametrize(
    "line",
    [
        "path.write_text(envelope.to_json())",
        "path.write_bytes(new_secret.encode())",
        "fh.write(payload)",
        "json.dump(result, fh)",
        "atomic_write(path, secret)",
        "path.write_text(data=payload)",
    ],
)
def test_a_file_write_of_a_secret_or_an_answer_fails(tmp_path: Path, line: str) -> None:
    assert _flags(tmp_path, line)


@pytest.mark.parametrize(
    "line",
    [
        "logger.info('Job %s on %s', payload.request_id, payload.command)",
        "logger.warning('%r unreadable', admin_token_file)",
        "logger.info('%s', params.get('bucket_id'))",
        "logger.info('%s', params['bucket_id'])",
        "logger.error('Job %s: %s', request_id, message)",
        "sys.stdout.write(result.stdout)",
        "task.exception(secret)",
        "catalog_entry.info(secret)",
        "path.write_text(text)",
    ],
)
def test_a_field_a_location_a_terminal_or_a_non_logger_passes(
    tmp_path: Path, line: str
) -> None:
    assert not _flags(tmp_path, line)
