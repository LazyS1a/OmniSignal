"""Retained Python metadata while waiting for child; excludes process/native RSS."""
import gc
import hashlib
import json
import tracemalloc

from omnisignal.workbench.publishing import _publication_input_digest
from omnisignal.workbench.store import encode
from test_publish_short_transactions import ready
from test_workbench_auto_editorial import setup


def measure(template, compact):
    gc.collect()
    tracemalloc.start()
    watched = {str(index):json.loads(template) for index in range(1000)}
    for key, item in watched.items():
        item['id'] = key
    selected = [dict(watched['0'])]
    originals = {'0':watched['0']}
    if compact:
        frozen = _publication_input_digest(selected, originals, watched)
        del originals, watched
    else:
        frozen = encode([selected, originals, watched])
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert frozen and selected
    return {'retained_bytes':current, 'peak_bytes':peak}


def test_1000_complete_synthetic_metadata_retained_memory(setup):
    store, _, item = ready(setup)
    with store.db() as db:
        source = json.loads(db.execute('SELECT document FROM assets WHERE id=?', (item['id'],)).fetchone()[0])
    # Start with a real complete offline fixture document, keeping every field;
    # add representative OCR and an unknown nested extension, not image bytes.
    source['ocr_text'] = 'Synthetic full metadata OCR. ' * 200
    source['future_extension'] = {'nested': ['preserved full value', {'number':42}]}
    template = encode(source)
    old, new = measure(template, False), measure(template, True)
    report = {'asset_count':1000, 'template_utf8_bytes':len(template.encode('utf-8')),
              'scope':'live Python watched/originals/frozen metadata only, not RSS or production',
              'before':old, 'after':new,
              'retained_saved_bytes':old['retained_bytes']-new['retained_bytes']}
    print('publication_metadata_memory=' + json.dumps(report, sort_keys=True))
    assert new['retained_bytes'] < old['retained_bytes'] / 10
    assert new['peak_bytes'] < old['peak_bytes']


def test_full_canonical_digest_covers_unknown_nested_fields_and_unicode():
    selected = [{'id':'one','revision':3,'sha256':'a'*64}]
    original = {'one':{'source':{'label':'合成来源🌊'},'future_extension':{'nested':[1,True,None,1.25,'\n"escaped']}}}
    watched = json.loads(json.dumps(original))
    baseline = _publication_input_digest(selected, original, watched)
    assert baseline == hashlib.sha256(encode([selected, original, watched]).encode('utf-8')).hexdigest()
    reordered = {'one':dict(reversed(list(original['one'].items())))}
    assert _publication_input_digest(selected, reordered, watched) == hashlib.sha256(
        encode([selected, reordered, watched]).encode('utf-8')).hexdigest()
    assert _publication_input_digest(selected, reordered, watched) != baseline  # Preserve prior encode ordering semantics.
    for section in range(3):
        values = json.loads(json.dumps([selected, original, watched]))
        if section == 0:
            values[0][0]['future_extension'] = {'unknown':'不应遗漏'}
        else:
            values[section]['one']['future_extension']['nested'][1] = False
        assert _publication_input_digest(*values) != baseline
