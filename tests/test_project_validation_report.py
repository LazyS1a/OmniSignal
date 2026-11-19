"""Synthetic SQLite/HTML tests, never evidence of real source changes."""
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import sqlite3

import pytest

from test_project_snapshots import setup, record, add
from omnisignal.workbench import project_cases
from omnisignal.workbench.project_validation import read_report, validate_baseline


def test_read_only_snapshot_report_and_no_secret_material(setup):
    store, asset, case = setup
    record(setup)
    before = store.path.read_bytes()
    report = read_report(store.path, case_ids=[case['id']])
    assert store.path.read_bytes() == before
    item = report['cases'][0]
    assert item['snapshot']['coverage_state'] == 'snapshot_complete'
    assert item['snapshot']['acquired_count'] == 1
    assert item['qualification']['current_qualified'] is None
    assert item['qualification']['files_and_signatures_verified'] is False
    assert item['members'][0]['image_sha'] == asset['sha256']
    assert item['integrity_issues'] == []
    serialized = json.dumps(report)
    for field in ('source_url', 'source_image_url', 'description', 'summary_zh', 'publication_root', 'actor'):
        assert '"' + field + '"' not in serialized


def test_real_helpers_detect_retained_member_role_and_revision_changes(setup):
    store, asset, case = setup
    record(setup)
    baseline = read_report(store.path)
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        current = project_cases.get_case(db, case['id'])
        project_cases.set_roles(db, case['id'], current['revision'], {asset['id']: 'hero'}, at='2026-11-12T01:00:00Z')
    result = read_report(store.path, baseline=baseline)['cases'][0]
    assert result['changes']['revision_changed']
    assert result['changes']['role_changed'] == [asset['id']]
    assert result['changes']['website_change_verified'] is None
    add(store, 2)
    result = read_report(store.path, baseline=baseline)['cases'][0]
    assert len(result['changes']['added_members']) == 1
    assert result['snapshot']['stale'] is True
    assert result['snapshot']['coverage_state'] == 'partial'


def test_asset_sha_corruption_reported_not_silently_qualified(setup):
    store, asset, _ = setup
    with store.db() as db:
        db.execute("UPDATE assets SET document=json_set(document,'$.sha256',?) WHERE id=?", ('0' * 64, asset['id']))
    item = read_report(store.path)['cases'][0]
    assert item['members'][0]['asset_sha_matches'] is False
    assert 'member_asset_sha_mismatch_or_missing' in item['integrity_issues']


def test_same_sha_candidates_are_relationship_candidates_not_verified_cases(setup):
    store, asset, case = setup
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        original = project_cases.get_case(db, case['id'])['source_project']
        other = {k: v for k, v in original.items() if k != 'id'}
        other.update(native_project_id='other-synthetic-project', observation_key='a' * 64)
        project_cases.link_import(db, asset, other, at='2026-11-12T01:00:00Z')
    report = read_report(store.path)
    candidate = report['same_sha_candidates'][0]
    assert candidate['source_project_count'] == 2
    assert candidate['image_sha'] == asset['sha256']
    assert candidate['independent_project_relationship_verified'] is None


def test_first_events_counted_per_scope_without_writing(setup):
    store, _, case = setup
    with store.db() as db:
        for i, scope in enumerate(('producer_published', 'other_scope')):
            db.execute('INSERT INTO case_qualification_events VALUES(?,?,?,?,?,?,?,?,?,?)',
                (str(i), case['id'], scope, 'first_qualified', case['revision'], 'fixture', '0' * 64,
                 '2026-11-12T01:00:00Z', 'fixture', '{}'))
    report = read_report(store.path)
    assert report['cases'][0]['first_qualified_events'] == 1
    assert read_report(store.path, baseline=report)['cases'][0]['changes']['first_qualified_delta'] == 0


def test_empty_old_database_is_blocked_without_schema_migration(tmp_path):
    path = tmp_path / 'old.sqlite'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE old_data(value TEXT)')
    before = path.read_bytes()
    report = read_report(path)
    assert report['status'] == 'blocked' and report['missing_tables']
    assert before == path.read_bytes()


@pytest.mark.parametrize('limit', [0, 6, True])
def test_bounded_selection(setup, limit):
    with pytest.raises(ValueError):
        read_report(setup[0].path, limit=limit)


def test_cli_exclusive_output_and_sanitized_errors(setup, tmp_path, capsys):
    spec = importlib.util.spec_from_file_location('validation_cli', Path(__file__).parents[1] / 'scripts/project_validation_report.py')
    cli = importlib.util.module_from_spec(spec); spec.loader.exec_module(cli)
    path = setup[0].path
    output = tmp_path / 'report.json'
    assert cli.main(['--database', str(path), '--output', str(output)]) == 0
    assert cli.main(['--database', str(path), '--output', str(output)]) == 2
    assert 'project_validation_report_failed' in capsys.readouterr().err
    assert cli.main(['--database', str(path), '--baseline', str(output)]) == 0
    assert json.loads(capsys.readouterr().out)['cases'][0]['changes']['status'] == 'compared'


def test_malformed_baseline_rejected(setup):
    baseline = read_report(setup[0].path)
    malformed = deepcopy(baseline)
    malformed['cases'][0]['members'][0]['image_sha'] = 'private arbitrary text'
    with pytest.raises(ValueError, match='invalid_validation_baseline'):
        validate_baseline(malformed)


def test_descriptor_complete_without_snapshot_is_not_current_complete(setup):
    store, _, case = setup
    with store.db() as db:
        db.execute("UPDATE project_source_projects SET descriptor=json_set(descriptor,'$.manifest.coverage_state','snapshot_complete')")
    item = read_report(store.path)['cases'][0]
    assert item['snapshot']['descriptor_coverage_state'] == 'snapshot_complete'
    assert item['snapshot']['coverage_state'] == 'unknown' and item['snapshot']['id'] is None


def test_historical_and_live_first_coexistence_is_reported(setup):
    store, _, case = setup
    with store.db() as db:
        for i, kind in enumerate(('first_qualified', 'first_observed_qualified')):
            db.execute('INSERT INTO case_qualification_events VALUES(?,?,?,?,?,?,?,?,?,?)',
                (str(i), case['id'], 'producer_published', kind, case['revision'], 'fixture', '0' * 64,
                 '2026-11-12T01:00:00Z', 'fixture', '{}'))
    assert 'historical_and_live_first_events_coexist' in read_report(store.path)['cases'][0]['integrity_issues']


def test_baseline_checks_asset_revision_and_member_sha_changes(setup):
    store, asset, case = setup
    baseline = read_report(store.path)
    with store.db() as db:
        db.execute("UPDATE assets SET revision=revision+1,document=json_set(document,'$.revision',revision+1) WHERE id=?", (asset['id'],))
        db.execute('UPDATE project_case_members SET image_sha=? WHERE case_id=?', ('1' * 64, case['id']))
    result = read_report(store.path, baseline=baseline)['cases'][0]
    assert result['changes']['asset_revision_changed'] == [asset['id']]
    assert result['changes']['sha_changed'] == [asset['id']]
    assert 'member_asset_sha_mismatch_or_missing' in result['integrity_issues']
