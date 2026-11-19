"""Validate the observed failure stays rejected while non-ad design remains valid."""
from copy import deepcopy
import pytest
from omnisignal.workbench.analysis import _result,HTTPAnalysisProvider
from omnisignal.workbench.store import Conflict
from test_workbench_analysis import SUGGESTION

@pytest.mark.parametrize('kind,purposes,valid',[
 ('advertisement',[],False),('advertisement',['brand'],True),
 ('advertisement',['conversion'],True),('advertisement',['brand','conversion'],True),
 ('reference',[],True),('uncertain',[],True),('advertisement',['brand','brand'],False)])
def test_result_contract_does_not_invent_purposes(kind,purposes,valid):
    value=deepcopy(SUGGESTION);value.update(kind=kind,purposes=purposes)
    before=deepcopy(value)
    if valid:assert _result(value,'fixture')['purposes']==purposes
    else:
        with pytest.raises(Conflict):_result(value,'fixture')
    assert value==before

@pytest.mark.parametrize('skills',[False,True])
def test_both_provider_lanes_receive_kind_purpose_constraint(skills):
    p=HTTPAnalysisProvider(api_key='fixture',model='fixture',base_url='https://example.invalid',design_skills=skills)
    assert 'kind=advertisement时purposes必须非空' in p.system_prompt
    assert '不要为了通过校验编造传播目的' in p.system_prompt
    if skills:
        from omnisignal.workbench.design_skills import versions
        # The specialized envelope and validator are unchanged. Existing
        # bound details remain publishable; full prompt content hashes bind
        # new provider identities independently of this schema version.
        assert versions()['prompt_version']=='omni-design-prompt-3'
