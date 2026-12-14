# Spec Delta

## ADDED Requirements

### Requirement: Ranking reuse preparation has one authoritative owner
The system SHALL prepare ordinary ranking reuse candidates and perform indexed lookup once using authoritative ranking inputs, while preserving checkpoint and replay compatibility inputs and existing identity verification.

#### Scenario: A fresh run evaluates ranking reuse
- **WHEN** a fresh run reaches ranking with eligible indexed reuse enabled
- **THEN** one authoritative ranking candidate set is prepared and checked for reusable results without speculative duplicate preparation by an upstream worker

#### Scenario: A resumed run supplies checkpoint reuse data
- **WHEN** a resumed or replayed run supplies a compatible checkpoint snapshot
- **THEN** the pipeline may use that snapshot as a compatibility input while preserving current candidate identity checks and avoiding a duplicate ordinary indexed lookup for the same candidates
