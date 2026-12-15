# Spec Delta

## MODIFIED Requirements

### Requirement: Stage boundaries persist changed results incrementally
The system SHALL persist authoritative changed stage results and affected run aggregates without rebuilding and rewriting the complete run snapshot during ordinary stage progress. The ordinary worker path SHALL provide changed records when available and SHALL retain an explicit full-snapshot path when the input is incomplete or compatibility repair is required.

#### Scenario: A stage completes for part of a run
- **WHEN** an ordinary stage boundary contains authoritative changes for only a subset of the run's jobs
- **THEN** the worker supplies those changed records and storage persists them with affected aggregates without rewriting unchanged job-stage records

#### Scenario: Ordinary progress lacks authoritative changed records
- **WHEN** a worker progress summary does not contain a complete, authoritative changed-record set
- **THEN** it uses the full-snapshot reconciliation path rather than inferring a delta from incomplete data

#### Scenario: A full reconciliation is required
- **WHEN** persisted state is missing, inconsistent, or requires compatibility repair
- **THEN** the system can rebuild authoritative state through an explicit full-snapshot or reconciliation path
