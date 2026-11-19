"""Offline regression only: no model calls or coercion of malformed results."""
from copy import deepcopy
import json
import sqlite3

import httpx
import pytest

from omnisignal.workbench.analysis import AnalysisService, HTTPAnalysisProvider, SYSTEM
from omnisignal.workbench.schema_diagnostics import safe_diagnostic, with_type_diagnostic
from omnisignal.workbench.taxonomy import validated_suggestion_taxonomy
from omnisignal.workbench.design_skills import system_prompt
from test_workbench_analysis import prepared, FakeProvider
from test_workbench_auto_editorial import SUGGESTION


@pytest.mark.parametrize('value,actual', [('beauty','string'),({'private':'do-not-store'},'object'),
    (None,'null'),(False,'boolean'),(42,'number'),([{'private':'do-not-store'}],'object')])
def test_failure_types_survive_commit_and_restart_without_resubmit(prepared,value,actual):
    store,asset=prepared
    output=deepcopy(SUGGESTION);output['taxonomy']['tags']['industry']=value
    calls=[]
    def handle(request):
        calls.append(request)
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(output)}}]})
    provider=HTTPAnalysisProvider(api_key='synthetic',model='synthetic',transport=httpx.MockTransport(handle))
    service=AnalysisService(store,provider)
    service.enqueue(asset['id'],asset['revision'],'synthetic')
    job=service.run_pending()
    suffix='[]' if isinstance(value,list) else ''
    expected={'code':'field_type','path':'result.taxonomy.tags.industry'+suffix,
              'expected_type':'string' if suffix else 'array','actual_type':actual}
    assert job['status']=='failed' and job['charged'] and job['suggestion'] is None
    assert job['failure_diagnostic']==expected
    restarted=AnalysisService(store,provider)
    assert restarted.jobs()[0]['failure_diagnostic']==expected
    assert restarted.run_pending() is None and len(calls)==1
    assert restarted.configuration()['used']==1
    assert 'do-not-store' not in json.dumps(restarted.jobs())
    assert store.asset(asset['id'])['revision']==asset['revision']


def test_valid_array_still_succeeds(prepared):
    store,asset=prepared
    provider=HTTPAnalysisProvider(api_key='synthetic',model='synthetic',transport=httpx.MockTransport(
        lambda _:httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(SUGGESTION)}}]})))
    service=AnalysisService(store,provider);service.enqueue(asset['id'],asset['revision'],'synthetic')
    result=service.run_pending()
    assert result['status']=='completed' and result['failure_diagnostic'] is None


@pytest.mark.parametrize('workers',[1,2])
def test_type_diagnostic_survives_journal_recovery(prepared,workers,monkeypatch):
    store,asset=prepared;calls=[]
    def callback(asset,image):
        calls.append(asset['id']);value=deepcopy(SUGGESTION)
        value['taxonomy']['tags']['industry']={'private':'never-store'}
        return value
    provider=FakeProvider(callback);provider.fork_for_worker=lambda:FakeProvider(callback)
    service=AnalysisService(store,provider,worker_count=workers)
    job=service.enqueue(asset['id'],asset['revision'],'synthetic')
    original=service._finish
    def locked(*args,**kwargs):raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(service,'_finish',locked)
    assert service.run_pending() is None
    record=service.journal.read(job['id'])
    assert record['phase']=='ready'
    assert record['outcome']['diagnostic']['actual_type']=='object'
    assert 'never-store' not in json.dumps(record)
    monkeypatch.setattr(service,'_finish',original)
    result,blocked=service.recover_pending()
    assert not blocked and result['status']=='failed'
    assert result['failure_diagnostic']['actual_type']=='object'
    assert service.run_pending() is None and len(calls)==1
    assert not service.journal.pending()


def test_old_diagnostic_compatible_and_extended_metadata_is_closed():
    old={'code':'field_type','path':'result.taxonomy.tags.industry'}
    assert safe_diagnostic(old)==old
    extended={**old,'expected_type':'array','actual_type':'object'}
    assert safe_diagnostic(json.dumps(extended))==extended
    for change in ({'actual_type':'secret-class-name'},{'actual_type':{}},{'expected_type':'object'},
                   {'code':'enum_invalid'},{'actual_type':'array'},{'raw_value':'secret'}):
        assert safe_diagnostic({**extended,**change}) is None
    output={'taxonomy':{'tags':{'industry':{'private':'secret'}}}}
    before=deepcopy(output)
    assert with_type_diagnostic(old,output)==extended
    assert output==before


@pytest.mark.parametrize('skills',[False,True])
def test_prompt_taxonomy_examples_are_valid_arrays_and_not_label_dictionaries(skills):
    prompt=system_prompt(SYSTEM) if skills else SYSTEM
    examples=[]
    for line in prompt.splitlines():
        if line.startswith('{"tags":'):
            examples.append(json.loads(line))
    assert examples
    for value in examples:
        validated_suggestion_taxonomy(value)
        assert all(isinstance(v,list) for v in value['tags'].values())
    assert '不是输出格式' in prompt
    if skills:
        assert '单标签也用数组' in prompt
        assert '包装对应result.taxonomy.tags.medium包含packaging' in prompt
