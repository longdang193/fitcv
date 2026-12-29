"""Stage 7 plan diagnostics must describe retained, not merely available proof."""
from pathlib import Path

import pytest
import yaml

from fitcv.agentic_cv_generation import build_cv_content_plan
from fitcv.evidence import build_profile_evidence_pool
from fitcv.pipeline_stage_runner import _execute_requirement_aware_shortlist_stage
from test_source_attested_requirements import clause, job


def _education_only_handoff(operator, count):
    profile = yaml.safe_load(Path('data/candidate_profile.v2.sample.yaml').read_text(encoding='utf-8'))
    for key in ('experiences', 'projects', 'skills', 'certifications'):
        profile[key] = []
    skills = ['Python', 'Kubernetes', 'Rust'][:count]
    education = profile['education'][0]
    education['evidence'] = education['evidence'][:count]
    for skill, item in zip(skills, education['evidence']):
        item.update(title=skill, text=f'Built a project using {skill}.')
        profile['skills'].append({'id': f'skill_{skill.lower()}', 'name': skill,
                                  'origin': 'extracted_explicit', 'confidence': .99,
                                  'support_status': 'supported', 'evidence_refs': [item['id']]})
    source = f' {operator.lower()} '.join(skills)
    leaf_ids = [skill.lower() for skill in skills]
    enriched = job(source, [
        clause('group', source, compound_operator=operator, child_occurrence_ids=leaf_ids),
        *[clause(oid, skill, kind='required_skill', skill=skill) for oid, skill in zip(leaf_ids, skills)],
    ])
    admitted, *_ = _execute_requirement_aware_shortlist_stage(
        run_id='budget-scope', state={}, profile=profile, passed_jobs=[enriched],
        config={'pipeline': {'shortlist_strategy': 'core_pareto_evidence_v1'},
                'evidence_retrieval': {'semantic_alignment': {'enabled': False}}},
        reporter=None, pipeline_store=object(), persist=False,
    )
    result = admitted[0]
    root = result['clause_coverage']['states'][0]
    assert root['state'] == 'S' and len(root['evidence_ids']) == count
    assert root['occurrence_id'] == 'group'
    evidence = [item for item in build_profile_evidence_pool(profile)
                if item['evidence_id'] in root['evidence_ids']]
    assert len(evidence) == count and all(item['source_section'] == 'education' for item in evidence)
    analysis = {'status': 'ready_for_generation', 'evidence_payload': evidence,
                'clause_coverage': result['clause_coverage'], 'requirement_coverage': result['stage5_evidence']}
    return analysis, result, profile


@pytest.mark.parametrize('operator,count,cap,expected', [
    ('AND', 3, 2, 'P'),  # normal budget removes one required part
    ('AND', 2, 2, 'S'),  # all independent parts retained
    ('OR', 3, 1, 'S'),   # a retained alternative suffices
    ('OR', 3, 0, 'U'),   # no approved evidence cannot support the OR
])
def test_stage7_root_coverage_follows_approved_claims(operator, count, cap, expected):
    analysis, result, profile = _education_only_handoff(operator, count)
    config = {'cv': {'composition': {'education': {'max_records': cap}}}} if cap != 2 else None
    plan = build_cv_content_plan(analysis, result, config=config, profile=profile)
    assert len(plan['approved_evidence_ids']) == min(count, cap)
    assert len(plan['approved_claims']) == min(count, cap)
    assert len([item for item in plan['omitted_evidence'] if item['reason'] == 'space_budget_exceeded']) == count - cap
    assert sum(len(row['supports_requirements']) for row in plan['approved_claims']) == min(count, cap)
    assert plan['supported_requirements'] == (['group'] if expected == 'S' else [])
    assert plan['audit_metadata']['unsupported_requirement_refs'] == ([] if expected == 'S' else ['group'])
    assert [(row['occurrence_id'], row['state']) for row in plan['audit_metadata']['source_attested_requirement_states']] == [('group', expected)]
    assert result['clause_coverage']['states'][0]['state'] == 'S'  # original assessment not mutated
