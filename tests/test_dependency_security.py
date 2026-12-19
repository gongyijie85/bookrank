"""Regression tests for dependency fixes and the release checks that enforce them."""

import json
import ntpath
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from packaging.version import Version
from werkzeug import security

ROOT = Path(__file__).resolve().parents[1]


def test_locked_development_dependencies_include_security_fixes():
    # GHSA-ghv9-86vm-4v8m and GHSA-m6qr-m48x-3xhh need 7.1.0.
    # GHSA-w3gc-668g-rf8f also affects 7.1.0. Check nested copies too.
    lock = json.loads((ROOT / 'package-lock.json').read_text(encoding='utf-8'))
    for path, package in lock['packages'].items():
        if path.endswith('node_modules/cross-spawn'):
            assert Version(package['version']) >= Version('7.1.1'), path
        # GHSA-q2hr-2g5m-vwhr also affects older 1.x lockfiles.
        if path.endswith('node_modules/brace-expansion') and package['version'].startswith('1.'):
            assert Version(package['version']) >= Version('1.1.21'), path


@pytest.fixture
def ci_jobs():
    return yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text(encoding='utf-8'))['jobs']


def test_release_requires_dependency_audit(ci_jobs):
    assert 'dependency-audit' in ci_jobs['deploy']['needs']


def test_dependency_audit_includes_js_development_tools(ci_jobs):
    audit = ci_jobs['dependency-audit']
    assert not audit.get('continue-on-error')
    assert any(
        step.get('run', '').strip() == 'npm audit --include=dev --package-lock-only'
        and not step.get('continue-on-error')
        for step in audit['steps']
    )


@pytest.mark.parametrize('job', ['lint-frontend', 'test'])
def test_ci_uses_locked_js_dependencies_without_install_scripts(ci_jobs, job):
    commands = [line.strip() for step in ci_jobs[job]['steps'] for line in step.get('run', '').splitlines()]
    assert 'npm ci --ignore-scripts' in commands
    assert all('npm install' not in line for line in commands)


@pytest.mark.parametrize(
    'workflow',
    ['trigger-weekly-report', 'trigger-new-books-sync', 'trigger-award-cover-sync', 'site-crawl-pipeline'],
)
def test_scheduled_sync_token_is_read_only_and_limited_to_checkout(workflow):
    path = ROOT / '.github/workflows' / f'{workflow}.yml'
    config = yaml.safe_load(path.read_text(encoding='utf-8'))
    for name, job in config['jobs'].items():
        permissions = job.get('permissions', config.get('permissions'))
        checks_out = any(step.get('uses', '').startswith('actions/checkout@') for step in job['steps'])
        assert permissions == ({'contents': 'read'} if checks_out else {}), name


@pytest.mark.parametrize('filename', ['NUL:', 'aux:', 'con.txt:', 'nested/COM1:'])
def test_safe_join_rejects_windows_device_names_with_empty_ads(monkeypatch, filename):
    # Emulate only this module's Windows path checks on Linux CI; do not mutate
    # the process-wide os module or open a device that could hang the test.
    monkeypatch.setattr(security, 'os', SimpleNamespace(name='nt', path=ntpath))

    assert security.safe_join('public', filename) is None


def test_safe_join_keeps_ordinary_windows_file_paths(monkeypatch):
    monkeypatch.setattr(security, 'os', SimpleNamespace(name='nt', path=ntpath))

    assert security.safe_join('public', 'covers/book.jpg') == 'public/covers/book.jpg'
