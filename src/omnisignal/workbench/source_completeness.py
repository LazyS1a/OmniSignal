"""Evidence about one public page snapshot, never permanent source completeness.

Counts alone cannot prove exhaustion. Unknown module types and unsupported
media keep the snapshot partial. This module does no network or database I/O.
"""
from __future__ import annotations

import hashlib
import json


VERSION = 'behance-modules-v1'
MAX_MODULES = 1000
MAX_IMAGES = 100


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()


def behance_snapshot(wrapper, native_id, choose_image):
    """Inspect the identity-bound SSR modules and explicit full-page flags.

    `allModules` must equal `modules`, not merely have the same length. Text
    modules are accounted for but not images. Cover renditions are separate.
    The caller first validates HTTP status, canonical URL and project identity.
    """
    project = wrapper['project']
    modules = project.get('modules')
    issues, images, module_ids = [], [], []
    if not isinstance(modules, list):
        modules = []
        issues.append('module_list_missing')
    if wrapper.get('isDoneFetching') is not True or wrapper.get('isFullPage') is not True or wrapper.get('isIframe') is not False:
        issues.append('page_completion_unproven')
    all_modules = project.get('allModules')
    if not isinstance(all_modules, list) or all_modules != modules:
        issues.append('module_inventory_mismatch')
    # Explicit continuation contradicts exhaustion, even if other flags say done.
    for container in (wrapper, project):
        if any(container.get(k) not in (None, False, '', []) for k in ('next', 'nextCursor', 'nextPage', 'hasNextPage', 'hasMore')):
            issues.append('continuation_present')
        info = container.get('pageInfo')
        if isinstance(info, dict) and (info.get('hasNextPage') is not False or info.get('endCursor')):
            issues.append('continuation_unproven')
    if len(modules) > MAX_MODULES:
        issues.append('module_limit')
    for module in modules[:MAX_MODULES]:
        if not isinstance(module, dict):
            issues.append('invalid_module'); continue
        mid = module.get('id')
        if isinstance(mid, bool) or not isinstance(mid, (int, str)) or not str(mid):
            issues.append('module_identity_missing')
        else:
            module_ids.append(str(mid))
        if module.get('projectId') is not None and str(module['projectId']) != str(native_id):
            issues.append('module_project_conflict'); continue
        kind = module.get('__typename')
        if kind == 'TextModule':
            continue
        if kind == 'MediaCollectionModule':
            parts = module.get('components')
            if not isinstance(parts, list) or not parts:
                issues.append('collection_components_missing'); continue
            if len(parts) > MAX_MODULES:
                issues.append('component_limit')
            nodes = parts[:MAX_MODULES]
        else:
            nodes = [module]
            if kind != 'ImageModule':
                # Legacy image-shaped nodes can still be collected, but do not
                # establish complete coverage of an unrecognized schema.
                issues.append('unsupported_module')
        for node in nodes:
            if not isinstance(node, dict):
                issues.append('invalid_component'); continue
            if node.get('projectId') is not None and str(node['projectId']) != str(native_id):
                issues.append('module_project_conflict'); continue
            chosen = choose_image(node)
            if chosen is None:
                issues.append('module_image_unresolved'); continue
            images.append(chosen)
    if len(module_ids) != len(set(module_ids)):
        issues.append('duplicate_module_identity')
    unique = list({i['url']: i for i in images}.values())
    if not unique:
        issues.append('project_images_missing')
    if len(unique) > MAX_IMAGES:
        issues.append('image_limit')
    issues = sorted(set(issues))
    state = 'truncated' if any(x.endswith('_limit') for x in issues) else ('partial' if issues else 'snapshot_complete')
    report = {'parser_version': VERSION, 'source_id': 'behance', 'native_id': str(native_id),
              'scope': 'public_static_images_at_observation', 'discovery_state': state,
              'expected_count': len(unique) if not issues else None,
              'discovered_count': len(unique), 'candidate_count': min(len(unique), MAX_IMAGES),
              'module_count': len(modules), 'module_ids': module_ids,
              'image_url_hashes': [hashlib.sha256(i['url'].encode()).hexdigest() for i in unique[:MAX_IMAGES]],
              'stop_reason': 'explicit_full_page_modules_exhausted' if not issues else issues[0],
              'issues': issues, 'module_inventory_hash': digest(modules),
              'end_evidence': {'isDoneFetching': wrapper.get('isDoneFetching') is True,
                               'isFullPage': wrapper.get('isFullPage') is True,
                               'allModules_match': isinstance(all_modules, list) and all_modules == modules}}
    report['snapshot_hash'] = digest(report)
    return unique[:MAX_IMAGES], report
