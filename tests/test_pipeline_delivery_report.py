import importlib.util
from pathlib import Path
import pytest
spec=importlib.util.spec_from_file_location('pipeline_delivery',Path(__file__).resolve().parents[1]/'scripts/pipeline_delivery_report.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

def test_units_unknowns_and_mixed_cohorts_are_not_conflated():
    r=m.compose({'new_unique_images':423,'first_qualified_events':1,'source_project_records':129,'day':'2026-11-12'},
        {'cohort':{'jobs':0}}, {'daily_received':500,'human_reviewed':None,'queries':[{}]}, {})
    assert len(r['metrics'])==8
    assert r['metrics'][2]['value'] is None and r['metrics'][3]['value'] is None
    assert r['metrics'][4]['unit']=='事件' and r['metrics'][6]['unit']=='张'
    assert r['supporting']['analysis_cohort']['jobs']==0
    assert r['supporting']['human_reviewed'] is None

def test_html_does_not_execute_evidence_text():
    r=m.compose({'observed_at':'<script>alert(1)</script>'},{},{},{})
    assert '<script>' not in m.render(r) and '&lt;script&gt;' in m.render(r)

def test_invalid_counter_is_rejected():
    with pytest.raises(ValueError):m.compose({'new_unique_images':True},{},{},{})
    with pytest.raises(ValueError):m.compose({'new_unique_images':float('nan')},{},{},{})
