"""Static field diagnostics, with the original validator as acceptance authority."""
from copy import deepcopy
import json

import pytest
from omnisignal.workbench.analysis import _result, DESIGN_FIELDS
from omnisignal.workbench.schema_diagnostics import (
    legacy_result_diagnostic, safe_diagnostic, schema_diagnostic,
)

SECRET = 'synthetic-private-value-must-not-be-retained'


def valid():
    return dict(purposes=[],kind='reference',reason='Visible synthetic geometry.',
                description='',ocr_text='',brand='',design={field:'' for field in DESIGN_FIELDS},
                taxonomy={'tags':{'industry':[],'medium':[],'task':[]},'note':'Synthetic visible evidence.'})


def alter(value, path, replacement, *, delete=False):
    parts=path.split('.')
    parent=value
    for part in parts[:-1]:parent=parent[part]
    if delete:parent.pop(parts[-1])
    else:parent[parts[-1]]=replacement


@pytest.mark.parametrize('path',[
    'purposes','kind','reason','description','ocr_text','brand','design','taxonomy',
    *['design.'+field for field in sorted(DESIGN_FIELDS)],
    'taxonomy.tags','taxonomy.note','taxonomy.tags.industry','taxonomy.tags.medium','taxonomy.tags.task',
])
def test_missing_known_fields_are_precise_and_original_validator_still_rejects(path):
    value=valid();alter(value,path,None,delete=True)
    expected={'code':'field_missing','path':'result.'+path}
    assert legacy_result_diagnostic(value,require_taxonomy=True)==expected
    assert safe_diagnostic(expected)==expected
    with pytest.raises((ValueError,TypeError,KeyError)):_result(value,'fixture',require_taxonomy=True)


@pytest.mark.parametrize('path,replacement,code',[
    ('kind',{},'field_type'),('kind',SECRET,'enum_invalid'),
    ('purposes',{},'field_type'),('purposes',[SECRET],'enum_invalid'),
    ('purposes',[{}],'field_type'),('purposes',['brand','brand'],'duplicate_values'),
    ('purposes',['brand']*3,'length_exceeded'),
    ('reason',None,'field_type'),('reason',' '*2000,'blank_text'),('reason','x'*2001,'length_exceeded'),
    ('description','x'*6001,'length_exceeded'),('ocr_text','x'*10001,'length_exceeded'),('brand','x'*201,'length_exceeded'),
    ('design',[],'field_type'),('design.palette',{},'field_type'),('design.palette','x'*1501,'length_exceeded'),
    ('taxonomy',[],'field_type'),('taxonomy.tags',[],'field_type'),
    ('taxonomy.tags.industry',[SECRET],'enum_invalid'),('taxonomy.tags.medium',[None],'field_type'),
    ('taxonomy.tags.task',['launch','launch'],'duplicate_values'),('taxonomy.tags.task',['launch']*5,'length_exceeded'),
    ('taxonomy.note',False,'field_type'),('taxonomy.note',' \n ','blank_text'),('taxonomy.note','x'*2001,'length_exceeded'),
])
def test_type_enum_length_duplicate_and_blank_failures(path,replacement,code):
    value=valid();alter(value,path,replacement)
    diagnostic_path='result.'+path
    if isinstance(replacement,list) and code in ('enum_invalid','field_type') and (path=='purposes' or path.startswith('taxonomy.tags.')):
        diagnostic_path+='[]'
    expected={'code':code,'path':diagnostic_path}
    assert legacy_result_diagnostic(value)==expected
    assert safe_diagnostic(json.dumps(expected))==expected
    assert SECRET not in json.dumps(expected)
    with pytest.raises((ValueError,TypeError,KeyError)):_result(value,'fixture',require_taxonomy=True)


@pytest.mark.parametrize('parent',['','design','taxonomy','taxonomy.tags'])
def test_extra_field_reports_parent_without_dynamic_unknown_key_or_value(parent):
    value=valid()
    target=value
    for part in parent.split('.') if parent else []:target=target[part]
    target[SECRET]={'value':SECRET}
    before=deepcopy(value)
    issue=legacy_result_diagnostic(value)
    assert issue=={'code':'unexpected_fields','path':'result'+('.'+parent if parent else '')}
    assert SECRET not in json.dumps(issue)
    assert value==before


def test_business_constraint_and_no_prompt_only_requirements_added():
    value=valid();value['kind']='advertisement'
    assert legacy_result_diagnostic(value)=={'code':'business_constraint','path':'result.purposes'}
    with pytest.raises(ValueError):_result(value,'fixture')
    # The current validator accepts optional taxonomy, empty design strings and
    # non-Chinese text. Diagnostics must not invent stricter acceptance rules.
    value=valid();value.pop('taxonomy')
    assert legacy_result_diagnostic(value) is None
    assert _result(value,'fixture')['kind']=='reference'
    value=valid();value['taxonomy']['note']=' '*2500+'ok'+' '*2500
    assert legacy_result_diagnostic(value) is None
    _result(value,'fixture',require_taxonomy=True)


@pytest.mark.parametrize('value',[None,[],SECRET,0,False])
def test_nonobject_response_has_static_type_diagnostic(value):
    assert legacy_result_diagnostic(value)=={'code':'field_type','path':'result'}


def test_safe_diagnostic_preserves_old_values_but_rejects_injections():
    prior=schema_diagnostic(ValueError('模型返回的素材类型无效'))
    assert safe_diagnostic(prior)=={'code':'kind_invalid','path':'result.kind'}
    assert safe_diagnostic(json.dumps(prior))==prior
    assert safe_diagnostic(None) is None
    for value in (
        {'code':'field_missing','path':'result.'+SECRET},
        {'code':SECRET,'path':'result.kind'},
        {'code':'enum_invalid','path':'result.kind','value':SECRET},
        {'code':'enum_invalid','path':'result.design'},
        {'code':'field_type','path':'result.purposes[0]'},
    ):
        assert safe_diagnostic(value) is None


def test_valid_boundaries_remain_accepted_and_unmodified():
    value=valid()
    for field,limit in [('reason',2000),('description',6000),('ocr_text',10000),('brand',200)]:value[field]='a'*limit
    value['design']={field:'a'*1500 for field in DESIGN_FIELDS}
    value['taxonomy']['note']='a'*2000
    before=deepcopy(value)
    assert legacy_result_diagnostic(value,require_taxonomy=True) is None
    _result(value,'fixture',require_taxonomy=True)
    assert value==before


def test_mixed_errors_preserve_historical_field_priority_without_echoing_unknown_keys():
    value = valid()
    del value['brand']
    value['taxonomy']['tags']['medium'] = SECRET
    value[SECRET] = False
    assert legacy_result_diagnostic(value) == {'code': 'field_missing', 'path': 'result.brand'}
    value['brand'] = ''
    assert legacy_result_diagnostic(value) == {'code': 'unexpected_fields', 'path': 'result'}
    del value[SECRET]
    assert legacy_result_diagnostic(value) == {'code': 'field_type', 'path': 'result.taxonomy.tags.medium'}


def test_legacy_taxonomy_distinguishes_absence_from_null_and_normalizes_only_known_fields():
    value = valid()
    value['reason'] = '  a reason  '
    value['taxonomy'] = {'tags': {'industry': ['other', 'beauty'], 'medium': [], 'task': []},
                         'note': '\x1c  visible evidence \x1f'}
    result = _result(value, 'fixture', require_taxonomy=True)
    assert result['reason'] == value['reason']
    assert result['taxonomy']['tags']['industry'] == ['beauty', 'other']
    assert result['taxonomy']['note'] == 'visible evidence'
    assert value['taxonomy']['tags']['industry'] == ['other', 'beauty']
    value['taxonomy'] = None
    assert legacy_result_diagnostic(value) == {'code': 'field_type', 'path': 'result.taxonomy'}
    del value['taxonomy']
    assert 'taxonomy' not in _result(value, 'fixture')
