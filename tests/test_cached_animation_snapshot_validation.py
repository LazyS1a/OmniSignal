import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from test_animated_image_refusal import animated_webp
from test_plan_pipeline import png

spec=importlib.util.spec_from_file_location('cache_validation',Path(__file__).parents[1]/'scripts/validate_cached_animation_snapshot.py')
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)


def snapshot(tmp_path):
    items=[]
    for i,(kind,data) in enumerate([('animated',animated_webp()),('static',png())]):
        file=tmp_path/f'{i}.blob';file.write_bytes(data)
        items.append({'expected':kind,'path':str(file),'size':len(data),'sha256':hashlib.sha256(data).hexdigest(),
                      'source_url':f'https://bpando.org/2026/11/13/fixture-{i}/','image_url':f'https://bpando.org/fixture-{i}.webp'})
    return {'items':items}


def test_isolated_snapshot_acceptance_checks_bytes_receipts_order_and_video(tmp_path,monkeypatch):
    for name in ('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES','OMNISIGNAL_WORKBENCH_COLLECTION_SOURCE_QUOTAS','OMNISIGNAL_WORKBENCH_COLLECTION_RESERVATIONS'):
        monkeypatch.delenv(name,raising=False)
    report=module.validate_snapshot(snapshot(tmp_path),tmp_path/'isolated')
    assert report['items'][0]['reclassified_without_retry'] and report['items'][1]['accepted_static']
    assert report['order']['image_order']==[0,1] and not report['order']['false_complete']
    assert report['video']['direct_video_not_candidate'] and report['video']['fallback_video_image_excluded']
    assert report['model_calls']==report['source_fetches']==0
    assert report['real_html_snapshot_available'] is False


@pytest.mark.parametrize('field,value',[('size',1),('sha256','0'*64)])
def test_snapshot_integrity_mismatch_refuses_replay(tmp_path,field,value):
    value_set=snapshot(tmp_path);value_set['items'][0][field]=value
    with pytest.raises(ValueError,match='snapshot_integrity_error'):
        module.validate_snapshot(value_set,tmp_path/'isolated')


def test_existing_output_directory_is_never_reused(tmp_path):
    with pytest.raises(ValueError,match='new_isolated_directory_required'):
        module.validate_snapshot(snapshot(tmp_path),tmp_path)
