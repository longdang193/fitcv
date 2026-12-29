"""Keep Stage 5 compound proof and Stage 7 CV selection consistent."""
from pathlib import Path

import pytest
import yaml

from fitcv.agentic_cv_generation import build_cv_content_plan, _build_generation_ready_analysis
from fitcv.evidence import build_profile_evidence_pool
from test_source_attested_requirements import job, clause, run


def stage7(result):
    profile = yaml.safe_load(Path('data/candidate_profile.v2.sample.yaml').read_text(encoding='utf-8'))
    ids = {eid for row in result['clause_coverage']['states'] for eid in row['evidence_ids']}
    evidence = [item for item in build_profile_evidence_pool(profile) if item['evidence_id'] in ids]
    analysis = {'status': 'ready_for_generation', 'evidence_payload': evidence,
                'requirement_coverage': result['stage5_evidence'],
                'clause_coverage': result['clause_coverage']}
    return analysis, profile


@pytest.mark.parametrize('operator, connector, expected', [('OR','or','S'), ('AND','and','P')])
def test_stage5_to_stage7_keeps_root_verdict_and_leaf_claims(operator, connector, expected):
    source = f'Python {connector} Kubernetes'
    result = run(job(source, [
        clause('group', source, compound_operator=operator, child_occurrence_ids=['py','kube']),
        clause('py', 'Python', kind='required_skill', skill='Python'),
        clause('kube','Kubernetes', kind='required_skill', skill='Kubernetes'),
    ], required_skills=['Python','Kubernetes']))
    assert result['clause_coverage']['states'][0]['state'] == expected
    analysis, profile = stage7(result)
    plan = build_cv_content_plan(analysis, result, profile=profile)
    assert plan['supported_requirements'] == (['group'] if expected == 'S' else [])
    assert plan['audit_metadata']['unsupported_requirement_refs'] == ([] if expected == 'S' else ['group'])
    assert plan['approved_claims'] and all(row['supports_requirements'] == ['py'] for row in plan['approved_claims'])
    ready = _build_generation_ready_analysis(analysis, profile, result)
    assert ready['readiness_diagnostics']['supported_requirements_count'] == int(expected == 'S')
    assert ready['readiness_diagnostics']['unsupported_requirements_count'] == int(expected != 'S')
    assert ready['requirement_priorities'][0]['occurrence_id'] == 'group'


def test_nested_or_and_and_inherit_proof_from_only_satisfied_paths():
    source = 'Python and SQL or Kubernetes'
    result = run(job(source, [
        clause('root',source, compound_operator='OR',child_occurrence_ids=['both','kube']),
        clause('both','Python and SQL',compound_operator='AND',child_occurrence_ids=['py','sql']),
        clause('py','Python',kind='required_skill',skill='Python'),
        clause('sql','SQL',kind='required_skill',skill='SQL'),
        clause('kube','Kubernetes',kind='required_skill',skill='Kubernetes'),
    ]))
    assert result['clause_coverage']['states'][0]['state'] == 'S'
    analysis, profile = stage7(result)
    plan = build_cv_content_plan(analysis,result,profile=profile)
    assert plan['supported_requirements'] == ['root']
    assert {req for row in plan['approved_claims'] for req in row['supports_requirements']} == {'py','sql'}


def test_unproven_inherited_qualifier_does_not_promote_root_or_leaf():
    source = 'Professional experience with Python or Kubernetes'
    result = run(job(source, [
        clause('root',source,compound_operator='OR',child_occurrence_ids=['py','kube'], qualifiers={'years_min': 20}),
        clause('py','Python',kind='required_skill',skill='Python'),
        clause('kube','Kubernetes',kind='required_skill',skill='Kubernetes'),
    ]))
    assert result['clause_coverage']['states'][0]['state'] != 'S'
    analysis,profile = stage7(result)
    plan = build_cv_content_plan(analysis,result,profile=profile)
    assert plan['supported_requirements'] == []
    assert 'root' in plan['audit_metadata']['unsupported_requirement_refs']
    assert not {'py','kube'} & set(plan['audit_metadata']['unsupported_requirement_refs'])
    assert not plan['approved_claims']


def test_identical_requirement_text_does_not_transfer_evidence_between_occurrences():
    source = 'Python\nPython'
    j = job(source, [clause('a','Python','B1',kind='required_skill',skill='Python'),
                     clause('b','Python','B2',kind='required_skill',skill='Python')])
    profile = yaml.safe_load(Path('data/candidate_profile.v2.sample.yaml').read_text(encoding='utf-8'))
    item = next(item for item in build_profile_evidence_pool(profile) if item['evidence_id']=='ev_exp_reporting_automation')
    analysis = {'status':'ready_for_generation', 'evidence_payload':[item], 'requirement_coverage':[
        {'source_requirement_id':'a','requirement':'Python','selected_support':'verified', 'supporting_evidence_ids':[item['evidence_id']]},
        {'source_requirement_id':'b','requirement':'Python','selected_support':'unsupported'},
    ]}
    plan = build_cv_content_plan(analysis,j,profile=profile)
    assert plan['supported_requirements'] == ['a']
    assert plan['audit_metadata']['unsupported_requirement_refs'] == ['b']
    assert plan['approved_claims'][0]['supports_requirements'] == ['a']
