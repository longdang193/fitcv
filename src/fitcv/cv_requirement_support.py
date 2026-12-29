"""Project source-attested Stage 5 proof into CV requirement summaries.

Root verdicts describe requirements; selected evidence describes exact leaves.
Never distribute a root verdict across the other alternatives of its compound.
"""
from collections import defaultdict

from fitcv.contracts import build_requirement_occurrences
from fitcv.requirement_source_blocks import verified_skill_leaves
from fitcv.shortlist_selection import (
    assess_requirement_occurrences,
    build_coverage_summary,
    iter_scoped_evidence_states,
)


def skill_requirement_tree(job):
    occurrences = build_requirement_occurrences(job)
    by_id = {row.occurrence_id: row for row in occurrences}
    parents = {child: row.occurrence_id for row in occurrences for child in row.child_occurrence_ids}
    roots = set()
    for leaf, _ in verified_skill_leaves(job):
        oid = str(leaf['occurrence_id'])
        seen = set()
        while oid in parents and oid not in seen:
            seen.add(oid)
            oid = parents[oid]
        if oid in by_id and oid not in seen:
            roots.add(oid)
    return occurrences, [row for row in occurrences if row.occurrence_id in roots]


def generation_requirement_support(analysis, job, evidence_ids):
    """Return root states, qualified leaf links, and managed occurrence IDs.

    The persisted scoped Stage 5 summary is authoritative. The older analysis
    adapter can instead supply verified per-occurrence descriptors; run those
    through the same compound evaluator (including inherited qualifiers).
    """
    occurrences, roots = skill_requirement_tree(job)
    by_id = {row.occurrence_id: row for row in occurrences}
    root_of = {}
    def visit(oid, root):
        if oid in root_of or oid not in by_id:
            return
        root_of[oid] = root
        for child in by_id[oid].child_occurrence_ids:
            visit(child, root)
    for root in roots:
        visit(root.occurrence_id, root.occurrence_id)

    selected = set(evidence_ids)
    coverage = analysis.get('clause_coverage') or job.get('clause_coverage')
    if not coverage or 'states' not in coverage:
        facts = []
        for row in analysis.get('requirement_coverage') or []:
            occurrence_id = str(row.get('occurrence_id') or '')
            source_id = str(row.get('source_requirement_id') or '')
            if occurrence_id and source_id and occurrence_id != source_id:
                continue
            oid = occurrence_id or source_id
            if oid not in root_of or row.get('selected_support') != 'verified':
                continue
            for eid in row.get('supporting_evidence_ids') or []:
                if eid in selected:
                    facts.append({**row, 'occurrence_id': oid, 'requirement_instance_id': oid,
                                  'requirement_id': oid, 'source_requirement_id': oid,
                                  'evidence_id': eid, 'support_status': 'supported'})
        coverage = build_coverage_summary(assess_requirement_occurrences(occurrences, facts))

    links = defaultdict(set)
    states = {str(row.get('occurrence_id')): row for row in coverage.get('states') or []}
    for root, leaf in iter_scoped_evidence_states(coverage):
        rid, oid = str(root.get('occurrence_id')), str(leaf.get('occurrence_id'))
        if root_of.get(oid) != rid:
            continue
        for finding in leaf.get('evidence_findings') or []:
            eid = str(finding.get('evidence_id') or '')
            if (eid in selected and finding.get('state') == 'S' and not finding.get('contradiction')
                    and not finding.get('qualifier_failure') and not finding.get('unmet_qualifiers')):
                links[oid].add(eid)

    def has_complete_path(oid):
        row = by_id[oid]
        if not row.child_occurrence_ids:
            return bool(links[oid])
        if row.qualifiers.get('parts') or row.qualifiers.get('required_parts'):
            # The persisted scope proof, not a path of individual leaf verdicts,
            # determines coverage of shared parts.
            return False
        checks = [child in by_id and has_complete_path(child) for child in row.child_occurrence_ids]
        return bool(checks) and (any(checks) if row.compound_operator == 'OR' else all(checks))

    summaries = []
    for root in roots:
        oid = root.occurrence_id
        state = states.get(oid, {})
        verdict = str(state.get('state') or 'U')
        proof_ids = set(state.get('evidence_ids') or [])
        # A scoped S verdict may use jointly attested shared parts. Preserve it
        # if its complete proof survives selection, or a full scoped leaf path
        # does. A merely partial/unknown Stage 5 verdict cannot be upgraded.
        if verdict == 'S' and not (proof_ids and proof_ids <= selected or has_complete_path(oid)):
            verdict = 'P' if any(links[leaf] for leaf, parent in root_of.items() if parent == oid) else 'U'
        summaries.append({'occurrence_id': oid, 'requirement': root.source_wording, 'state': verdict,
                          'compound_operator': root.compound_operator})
    return summaries, {oid: sorted(eids) for oid, eids in links.items() if eids}, root_of
