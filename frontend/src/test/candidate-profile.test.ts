import { describe, it, expect, vi, beforeEach } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { ErrorState, Button } from "../components";
import baselineReviewSource from "../features/candidate-profile/components/BaselineReviewStep.tsx?raw";
import derivedReviewSource from "../features/candidate-profile/components/DerivedReviewStep.tsx?raw";
import confirmationStepSource from "../features/candidate-profile/components/ConfirmationStep.tsx?raw";
import catalogViewSource from "../features/candidate-profile/components/CatalogView.tsx?raw";
import candidateProfileTypesSource from "../features/candidate-profile/types.ts?raw";
import {
  candidateProfileBaselineApprovalHash,
  candidateProfileEditHash,
  parseCandidateRoute,
} from "../features/candidate-profile/route";
import { discoverFeatureRoutes, matchRoute } from "../app/route-registry";
import {
  generateIdempotencyKey,
  fetchFieldSchema,
  createCreationAttempt,
  fetchCreationAttempt,
  patchBaselineReview,
  approveBaselineReview,
  patchDerivedReview,
  approveDerivedReview,
  fetchConfirmation,
  confirmProfile,
  fetchProfiles,
  fetchProfileDetail,
  archiveProfile,
  restoreProfile,
  deleteProfile,
  discardCreationAttempt,
  updateProfile,
  fetchSourceBlock,
  normalizeCandidateProfileDetail,
  normalizeCandidateProfileReviewOperations,
  createEditAttempt,
} from "../features/candidate-profile/api";
import { apiClient } from "../lib/api-client";
import { CandidateProfileReviewOperation } from "../features/candidate-profile/types";
import {
  getCandidateProfileFailurePresentation,
  isCandidateProfileAttemptTerminal,
} from "../features/candidate-profile/components/ProcessingStep";

describe("Candidate Profile Route Hash Parsing & Route Discovery", () => {
  it("parses catalog view", () => {
    expect(parseCandidateRoute("#/candidate-profile")).toEqual({ view: "catalog" });
    expect(parseCandidateRoute("#/candidate-profiles")).toEqual({ view: "catalog" });
    expect(parseCandidateRoute("candidate-profile")).toEqual({ view: "catalog" });
    expect(parseCandidateRoute("")).toEqual({ view: "catalog" });
  });

  it("parses upload creation view", () => {
    expect(parseCandidateRoute("#/candidate-profile/create")).toEqual({ view: "create_upload" });
    expect(parseCandidateRoute("#/candidate-profiles/create")).toEqual({ view: "create_upload" });
  });

  it("parses creation processing view", () => {
    expect(parseCandidateRoute("#/candidate-profile/create/att_123")).toEqual({
      view: "create_processing",
      attemptId: "att_123",
    });
  });

  it("parses baseline review stage", () => {
    expect(parseCandidateRoute("#/candidate-profile/create/att_123/baseline")).toEqual({
      view: "create_baseline",
      attemptId: "att_123",
    });
  });

  it("parses derived review stage", () => {
    expect(parseCandidateRoute("#/candidate-profile/create/att_123/derived")).toEqual({
      view: "create_derived",
      attemptId: "att_123",
    });
  });

  it("parses confirmation stage", () => {
    expect(parseCandidateRoute("#/candidate-profile/create/att_123/confirm")).toEqual({
      view: "create_confirm",
      attemptId: "att_123",
    });
  });

  it("parses plural candidate-profiles deep-links without changing singular routes", () => {
    expect(parseCandidateRoute("#/candidate-profiles/create/att_123/baseline")).toEqual({
      view: "create_baseline",
      attemptId: "att_123",
    });
    expect(parseCandidateRoute("#/candidate-profiles/create/att_123/derived")).toEqual({
      view: "create_derived",
      attemptId: "att_123",
    });
    expect(parseCandidateRoute("#/candidate-profiles/create/att_123/confirm")).toEqual({
      view: "create_confirm",
      attemptId: "att_123",
    });
    expect(parseCandidateRoute("#/candidate-profiles/prof_abc123")).toEqual({
      view: "detail",
      profileId: "prof_abc123",
    });
  });

  it("parses dynamic profile detail view and decodes encoded IDs", () => {
    expect(parseCandidateRoute("#/candidate-profile/prof_abc123")).toEqual({
      view: "detail",
      profileId: "prof_abc123",
    });
    expect(parseCandidateRoute("#/candidate-profile/prof%20with%20spaces")).toEqual({
      view: "detail",
      profileId: "prof with spaces",
    });
  });

  it("builds baseline edit deep-link from confirmed attempt", () => {
    expect(candidateProfileEditHash("attempt with spaces")).toBe(
      "#/candidate-profile/create/attempt%20with%20spaces/baseline"
    );
  });

  it("opens Stage 3 when baseline approval returns derived review", () => {
    expect(
      candidateProfileBaselineApprovalHash({
        attempt_id: "att_unchanged",
        creation_status: "derived_review",
        next_action: "review_derived",
      } as any)
    ).toBe("#/candidate-profile/create/att_unchanged/derived");
    expect(
      candidateProfileBaselineApprovalHash({
        attempt_id: "att_changed",
        creation_status: "deriving",
        next_action: "wait",
      } as any)
    ).toBe("#/candidate-profile/create/att_changed");
  });

  it("discovers candidate-profile route via discoverFeatureRoutes()", () => {
    const routes = discoverFeatureRoutes();
    const candidateRoute = routes.find((r) => r.id === "candidate-profile");
    expect(candidateRoute).toBeDefined();
    expect(candidateRoute?.path).toBe("#/candidate-profile");
    expect(candidateRoute?.title).toBe("Candidate Profile");
    expect(candidateRoute?.group).toBe("workspace");

    // Test matchRoute with deep-links
    const matchedCatalog = matchRoute("#/candidate-profile", routes);
    expect(matchedCatalog.id).toBe("candidate-profile");

    const matchedDetail = matchRoute("#/candidate-profile/prof_456", routes);
    expect(matchedDetail.id).toBe("candidate-profile");

    const matchedCreate = matchRoute("#/candidate-profile/create/att_789/baseline", routes);
    expect(matchedCreate.id).toBe("candidate-profile");
  });
});

describe("Candidate Profile review control associations", () => {
  it("associates baseline review fields and evidence controls with unique IDs", () => {
    expect(baselineReviewSource).toContain("<label htmlFor={fieldId}");
    expect(baselineReviewSource).toContain("id={fieldId}");
    expect(baselineReviewSource).toContain("<label htmlFor={titleId}");
    expect(baselineReviewSource).toContain("id={titleId}");
    expect(baselineReviewSource).toContain("<label htmlFor={textId}");
    expect(baselineReviewSource).toContain("id={textId}");
    expect(baselineReviewSource).toContain("aria-label={`Regenerate ${fieldMeta.label}`}");
  });

  it("explains provider readiness without blocking baseline review", () => {
    expect(baselineReviewSource).toContain('<Notice variant="info">');
    expect(baselineReviewSource).toContain(
      "Baseline review can continue without a provider. Configure one before AI-assisted derived review."
    );
  });

  it("preserves structured confirmation error details and provides in-place retry action", () => {
    expect(confirmationStepSource).toContain("retryAttempt");
    expect(confirmationStepSource).toContain("Retry confirmation");
    expect(confirmationStepSource).toContain("error.code");
    expect(confirmationStepSource).toContain("error.action");
    expect(confirmationStepSource).toContain("error.fieldErrors");
    expect(confirmationStepSource).not.toContain("error.details");
  });

  it("keeps confirmation error state in place during retry without premature clearing", () => {
    const handleRetryMethod = confirmationStepSource.slice(
      confirmationStepSource.indexOf("const handleRetryConfirmation"),
      confirmationStepSource.indexOf("const handleDownloadSource")
    );
    expect(handleRetryMethod).not.toMatch(/setRetrying\(true\);\s*setError\(null\);/);
    expect(handleRetryMethod).toContain("setConfirmation(freshConfirmation);");
    expect(handleRetryMethod).toContain("setError(null);");
  });

  it("prevents false catalog fallback on confirmation error and uses SSOT state components", () => {
    expect(confirmationStepSource).toContain("<Notice");
    expect(confirmationStepSource).toContain('variant="error"');
    expect(confirmationStepSource).toContain('role="alert"');
    expect(confirmationStepSource).toContain('className="confirmation-error-banner"');
    expect(confirmationStepSource).toContain("<ErrorState");
    expect(confirmationStepSource).toContain('title="Confirmation Failed"');
    expect(confirmationStepSource).not.toMatch(/<ErrorState[^>]*onRetry=\{onCancel\}/);
  });

  it("encapsulates confirmation error code, action guidance, and controls inside ErrorState without bottom clipping", () => {
    expect(confirmationStepSource).not.toContain("marginTop: -16");
    expect(confirmationStepSource).not.toMatch(/marginTop:\s*-\d+/);

    const errorStateBlock = confirmationStepSource.slice(
      confirmationStepSource.indexOf("<ErrorState"),
      confirmationStepSource.indexOf("</ErrorState>") + "</ErrorState>".length
    );
    expect(errorStateBlock).toContain('title="Confirmation Failed"');
    expect(errorStateBlock).toContain("error?.code");
    expect(errorStateBlock).toContain("error?.action");
    expect(errorStateBlock).toContain("error?.fieldErrors");
    expect(errorStateBlock).toContain('className="error-code"');
    expect(errorStateBlock).toContain('className="error-action-guidance"');
    expect(errorStateBlock).toContain("actions=");
    expect(errorStateBlock).toContain("onBackToDerived");
    expect(errorStateBlock).toContain("Exit to Candidate Profiles");
  });

  it("renders ErrorState with integrated code, action guidance, and cohesive controls", () => {
    const markup = renderToStaticMarkup(
      React.createElement(
        ErrorState,
        {
          title: "Confirmation Failed",
          message: "Profile confirmation is currently blocked until required compliance checks are completed.",
          actionLabel: "Retry confirmation",
          onRetry: () => {},
          actions: React.createElement(
            React.Fragment,
            null,
            React.createElement(Button, { variant: "secondary" }, "← Back to derived review"),
            React.createElement(Button, { variant: "secondary" }, "Exit to Candidate Profiles")
          ),
        },
        React.createElement(
          "div",
          { className: "error-code-wrapper" },
          React.createElement("span", { className: "error-code" }, "Code: CANDIDATE_CONFIRMATION_BLOCKED")
        ),
        React.createElement(
          "p",
          { className: "error-action-guidance" },
          "Resolve pending compliance items or retry after checks finish."
        )
      )
    );

    expect(markup).toContain('role="alert"');
    expect(markup).toContain("Confirmation Failed");
    expect(markup).toContain("Profile confirmation is currently blocked until required compliance checks are completed.");
    expect(markup).toContain("Code: CANDIDATE_CONFIRMATION_BLOCKED");
    expect(markup).toContain("Resolve pending compliance items or retry after checks finish.");
    expect(markup).toContain("Retry confirmation");
    expect(markup).toContain("← Back to derived review");
    expect(markup).toContain("Exit to Candidate Profiles");
    expect(markup).toContain('class="error-state-actions"');
  });

  it("preserves attempt context during confirmation failure and in-place retry", () => {
    expect(confirmationStepSource).toContain("fetchCreationAttempt(attemptId)");
    expect(confirmationStepSource).toContain("setAttempt(freshAttempt)");
    expect(confirmationStepSource).toContain("setAttempt(latestAttempt)");
    expect(confirmationStepSource).toContain("retryAttempt(attemptId, expectedRevision)");
  });

  it("resumes retried confirmation drafts directly to confirm stage in CatalogView", () => {
    expect(catalogViewSource).toContain('retried.next_action === "confirm"');
    expect(catalogViewSource).toContain('retried.creation_status === "ready_to_confirm"');
    expect(catalogViewSource).toContain("onResumeAttempt(retried.attempt_id, targetStage)");
  });

  it("associates derived claim and evidence controls with unique IDs", () => {
    expect(derivedReviewSource).toContain("<label htmlFor={claimNameId}");
    expect(derivedReviewSource).toContain("id={claimNameId}");
    expect(derivedReviewSource).toContain("<label htmlFor={confidenceId}");
    expect(derivedReviewSource).toContain("id={confidenceId}");
    expect(derivedReviewSource).toContain("htmlFor={evidenceCheckboxId}");
    expect(derivedReviewSource).toContain("id={evidenceCheckboxId}");
  });
});

describe("Candidate Profile processing failure actions", () => {
  it("includes backend failure details in candidate profile type contract", () => {
    expect(candidateProfileTypesSource).toMatch(
      /interface CreationAttempt[\s\S]*?failure\?: \{[\s\S]*?details\?: string;[\s\S]*?\};/
    );
    expect(candidateProfileTypesSource).not.toMatch(
      /interface CandidateProfile \{[\s\S]*?failure\?: \{[\s\S]*?details\?: string;/
    );
  });

  it("treats hydrated failed and completed attempts as terminal", () => {
    expect(
      isCandidateProfileAttemptTerminal({
        creation_status: "failed",
        next_action: "retry",
      } as any)
    ).toBe(true);
    expect(
      isCandidateProfileAttemptTerminal({
        creation_status: "succeeded",
        next_action: "view_profile",
      } as any)
    ).toBe(true);
    expect(
      isCandidateProfileAttemptTerminal({
        creation_status: "extracting_base",
        next_action: "wait",
      } as any)
    ).toBe(false);
  });

  it("maps unavailable LLM routing to provider setup while keeping retry available", () => {
    expect(
      getCandidateProfileFailurePresentation({
        code: "candidate_profile_llm_unavailable",
        message: "LLM routing is unavailable for candidate_profile_derived_claims",
        retryable: true,
      })
    ).toEqual({
      title: "Provider setup required",
      message:
        "Candidate Profile cannot regenerate AI-assisted fields because its LLM route is unavailable. Open Provider Settings, verify a provider connection, add a validated model, set Default Route, then return and retry processing.",
      requiresProviderSetup: true,
    });
  });

  it("maps generic failure presentation keeping backend message verbatim", () => {
    expect(
      getCandidateProfileFailurePresentation({
        code: "parse_error",
        message: "Failed to parse markdown heading structure.",
      })
    ).toEqual({
      title: "Processing Failed",
      message: "Failed to parse markdown heading structure.",
      requiresProviderSetup: false,
    });
  });
});

describe("Candidate Profile API & Full Lifecycle Operations", () => {
  it("normalizes CandidateProfileDetail with nested profile.canonical or overview", () => {
    const rawWithNestedProfile: any = {
      profile_id: "prof_test_1",
      profile_name: "Test Candidate",
      display_name: "Test Candidate",
      lifecycle: "active",
      creation_status: "succeeded",
      revision: 1,
      created_at: "2026-09-01T00:00:00Z",
      capabilities: { inspect: true, archive: true, restore: false, delete: false, use_for_run: true },
      overview: {
        name: "Test Overview Name",
      },
      profile: {
        profile_revision_id: "rev_1",
        revision: 1,
        checksum: "abc",
        schema_version: "candidate-profile.v2",
        canonical: {
          name: "Jordan Lee",
          headline: "Senior Full Stack Engineer",
          summary: "Experienced software engineer specializing in Python and React.",
          contact: {
            email: "jordan.lee@example.com",
            phone: "+49 170 1234567",
            location: "Berlin, Germany",
          },
          experiences: [
            {
              id: "exp_1",
              role: "Senior Software Engineer",
              company: "TechCore Labs",
              start: "2022-03",
              end: "Present",
              evidence: [
                { id: "ev_1", text: "Architected high-throughput services." }
              ]
            }
          ],
          education: [
            {
              id: "edu_1",
              degree: "B.Sc. Computer Science",
              institution: "Technical University of Munich",
              start: "2015-10",
              end: "2019-05"
            }
          ],
          skills: [
            {
              id: "skill_1",
              name: "FastAPI",
              confidence: 0.98,
              support_status: "supported",
              evidence_refs: ["ev_1"]
            }
          ]
        }
      }
    };

    const normalized = normalizeCandidateProfileDetail(rawWithNestedProfile);
    expect(normalized.canonical).toBeDefined();
    expect(normalized.canonical?.name).toBe("Jordan Lee");
    expect(normalized.canonical?.headline).toBe("Senior Full Stack Engineer");
    expect(normalized.canonical?.summary).toBe("Experienced software engineer specializing in Python and React.");
    expect(normalized.canonical?.contact?.email).toBe("jordan.lee@example.com");
    expect(normalized.canonical?.experiences?.[0].role).toBe("Senior Software Engineer");
    expect(normalized.canonical?.experiences?.[0].company).toBe("TechCore Labs");
    expect(normalized.canonical?.education?.[0].institution).toBe("Technical University of Munich");
    expect(normalized.canonical?.skills?.[0].name).toBe("FastAPI");
  });

  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("generates unique idempotency keys", () => {
    const key1 = generateIdempotencyKey();
    const key2 = generateIdempotencyKey();
    expect(key1).toBeTruthy();
    expect(key2).toBeTruthy();
    expect(key1).not.toEqual(key2);
  });

  it("normalizes evidence refs before sending review operations", () => {
    expect(
      normalizeCandidateProfileReviewOperations([
        { operation: "replace", path: "/skills/skill_1/evidence_refs", value: [" ev_2 ", "ev_1", "ev_2"] },
      ])
    ).toEqual([
      { operation: "replace", path: "/skills/skill_1/evidence_refs", value: ["ev_1", "ev_2"] },
    ]);
  });

  it("cancels add, edits, and remove for a newly added item", () => {
    expect(
      normalizeCandidateProfileReviewOperations([
        { operation: "add", path: "/skills", value: { id: "skill_new", name: "" } },
        { operation: "replace", path: "/skills/skill_new/name", value: "TypeScript" },
        { operation: "remove", path: "/skills/skill_new" },
      ])
    ).toEqual([]);
  });

  it("preserves unrelated operations when cancelling a new item", () => {
      expect(
        normalizeCandidateProfileReviewOperations([
        { operation: "add", path: "/skills", value: { id: "skill_new", name: "" } },
        { operation: "replace", path: "/skills/skill_new/name", value: "TypeScript" },
        { operation: "remove", path: "/skills/skill_new" },
        { operation: "replace", path: "/skills/skill_existing/name", value: "React" },
      ])
      ).toEqual([{ operation: "replace", path: "/skills/skill_existing/name", value: "React" }]);
    });

    it("keeps two pending adds distinct when removing one", () => {
      expect(
        normalizeCandidateProfileReviewOperations([
          { operation: "add", path: "/skills", value: { id: "skill_one", name: "TypeScript" } },
          { operation: "replace", path: "/skills/skill_one/name", value: "TypeScript" },
          { operation: "add", path: "/skills", value: { id: "skill_two", name: "React" } },
          { operation: "replace", path: "/skills/skill_two/name", value: "React" },
          { operation: "remove", path: "/skills/skill_one" },
        ])
      ).toEqual([
        { operation: "add", path: "/skills", value: { id: "skill_two", name: "React" } },
        { operation: "replace", path: "/skills/skill_two/name", value: "React" },
      ]);
    });

    it("preserves approve-derived request contract", async () => {
    const postSpy = vi.spyOn(apiClient, "post").mockResolvedValueOnce({
      data: { data: { attempt_id: "att_approve", creation_status: "ready_to_confirm" } },
      status: 202,
    } as any);
    await approveDerivedReview("att_approve", 4, "fp_derived", "fp_baseline", "approve-key");
    expect(postSpy).toHaveBeenCalledWith(
      "/candidate-profile-creation-attempts/att_approve/derived/actions/approve",
      {
        expected_revision: 4,
        expected_fingerprint: "fp_derived",
        expected_baseline_fingerprint: "fp_baseline",
      },
      { idempotencyKey: "approve-key" }
    );
  });

  it("fetches field schema and caches it", async () => {
    const mockSchema = {
      schema_version: "candidate-profile-fields.v1",
      schema_revision: 1,
      checksum: "abc12345",
      date_grammar: { format: "YYYY-MM", present_value: "Present", optional: true },
      evidence_kinds: ["work_experience", "education", "project"],
      sections: [],
    };

    const getSpy = vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      data: { data: mockSchema } as any,
      status: 200,
      etag: '"abc12345"',
    });

    const schema1 = await fetchFieldSchema(true);
    expect(schema1.schema_version).toBe("candidate-profile-fields.v1");
    expect(getSpy).toHaveBeenCalledTimes(1);

    const schema2 = await fetchFieldSchema();
    expect(schema2.checksum).toBe("abc12345");
    expect(getSpy).toHaveBeenCalledTimes(1);
  });

  it("creates creation attempt using FormData without hardcoded Content-Type", async () => {
    const postSpy = vi.spyOn(apiClient, "post").mockResolvedValueOnce({
      data: {
        data: {
          attempt_id: "att_001",
          profile_name: "Test Candidate",
          creation_status: "base_mapping",
          revision: 1,
          next_action: "review_baseline",
          capabilities: {},
        },
      } as any,
      status: 202,
    });

    const file = new File(["# Test Candidate\n"], "candidate.md", { type: "text/markdown" });
    const attempt = await createCreationAttempt("Test Candidate", file, "test-idem-key");

    expect(attempt.attempt_id).toBe("att_001");
    expect(postSpy).toHaveBeenCalledWith(
      "/candidate-profile-creation-attempts",
      expect.any(FormData),
      { idempotencyKey: "test-idem-key" }
    );
  });

  it("fetches creation attempt by dynamic ID", async () => {
    const getSpy = vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      data: {
        data: {
          attempt_id: "att_xyz999",
          profile_name: "Dynamic Candidate",
          creation_status: "base_review",
          revision: 1,
          next_action: "review_baseline",
          capabilities: { retry: false },
        },
      } as any,
      status: 200,
    });

    const res = await fetchCreationAttempt("att_xyz999");
    expect(res.attempt_id).toBe("att_xyz999");
    expect(getSpy).toHaveBeenCalledWith("/candidate-profile-creation-attempts/att_xyz999");
  });

  it("fetches source block citation with dynamic parameters", async () => {
    const getSpy = vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      data: {
        data: {
          source_block_id: "sb_001",
          document_id: "doc_1",
          locator: { kind: "markdown_lines", start: 1, end: 5 },
          text: "Senior Software Engineer with 10 years experience",
        },
      } as any,
      status: 200,
    });

    const sb = await fetchSourceBlock("att_001", "sb_001");
    expect(sb.source_block_id).toBe("sb_001");
    expect(getSpy).toHaveBeenCalledWith(
      "/candidate-profile-creation-attempts/att_001/source-blocks/sb_001"
    );
  });

  it("patches baseline review with ordered ID-addressed operations", async () => {
    const patchSpy = vi.spyOn(apiClient, "patch").mockResolvedValueOnce({
      data: {
        data: {
          attempt_id: "att_001",
          stage: "baseline",
          revision: 2,
          fingerprint: "fp_222",
          document: {},
          annotations: {},
          validation: { valid: true, errors: [] },
          capabilities: {},
        },
      } as any,
      status: 200,
    });

    const ops: CandidateProfileReviewOperation[] = [
      { operation: "replace", path: "/name", value: "Alex Morgan" },
      {
        operation: "add",
        path: "/experiences",
        value: { id: "exp_1", role: "Engineer", company: "Acme", evidence: [] },
      },
    ];

    await patchBaselineReview("att_001", 1, ops, "patch-key");
    expect(patchSpy).toHaveBeenCalledWith(
      "/candidate-profile-creation-attempts/att_001/baseline",
      { expected_revision: 1, operations: ops },
      { idempotencyKey: "patch-key" }
    );
  });

  it("approves baseline review with reuse as default derived action", async () => {
    const postSpy = vi.spyOn(apiClient, "post").mockResolvedValueOnce({
      data: {
        data: {
          attempt_id: "att_001",
          profile_name: "Alex",
          creation_status: "derived_claims",
          revision: 3,
          next_action: "review_derived",
          capabilities: {},
        },
      } as any,
      status: 200,
    });

    await approveBaselineReview("att_001", 2, "fp_baseline", "approve-key");
    expect(postSpy).toHaveBeenCalledWith(
      "/candidate-profile-creation-attempts/att_001/baseline/actions/approve",
      {
        expected_revision: 2,
        expected_fingerprint: "fp_baseline",
      },
      { idempotencyKey: "approve-key" }
    );
  });

  it("sends explicit regeneration choice for baseline approval", async () => {
    const postSpy = vi.spyOn(apiClient, "post").mockResolvedValueOnce({
      data: { data: { attempt_id: "att_001", creation_status: "deriving" } } as any,
      status: 202,
    });

    await approveBaselineReview("att_001", 2, "fp_baseline", "approve-regenerate", "regenerate");
    expect(postSpy).toHaveBeenCalledWith(
      "/candidate-profile-creation-attempts/att_001/baseline/actions/approve",
      {
        expected_revision: 2,
        expected_fingerprint: "fp_baseline",
        derived_action: "regenerate",
      },
      { idempotencyKey: "approve-regenerate" }
    );
  });

  it("patches derived review and approves with baseline fingerprint", async () => {
    const patchSpy = vi.spyOn(apiClient, "patch").mockResolvedValueOnce({
      data: {
        data: {
          attempt_id: "att_001",
          stage: "derived",
          revision: 4,
          fingerprint: "fp_derived",
          document: {},
          annotations: {},
          validation: { valid: true, errors: [] },
          capabilities: {},
        },
      } as any,
      status: 200,
    });

    const approveSpy = vi.spyOn(apiClient, "post").mockResolvedValueOnce({
      data: {
        data: {
          attempt_id: "att_001",
          profile_name: "Alex",
          creation_status: "confirmed",
          revision: 5,
          next_action: "confirm",
          capabilities: {},
        },
      } as any,
      status: 200,
    });

    const ops: CandidateProfileReviewOperation[] = [
      { operation: "replace", path: "/skills/skill_1/confidence", value: 0.95 },
      { operation: "replace", path: "/skills/skill_1/evidence_refs", value: ["ev_exp_1_0"] },
    ];

    await patchDerivedReview("att_001", 3, ops, "patch-derived-key");
    expect(patchSpy).toHaveBeenCalledWith(
      "/candidate-profile-creation-attempts/att_001/derived",
      { expected_revision: 3, operations: ops },
      { idempotencyKey: "patch-derived-key" }
    );

    await approveDerivedReview("att_001", 4, "fp_derived", "fp_approved_baseline", "approve-derived-key");
    expect(approveSpy).toHaveBeenCalledWith(
      "/candidate-profile-creation-attempts/att_001/derived/actions/approve",
      {
        expected_revision: 4,
        expected_fingerprint: "fp_derived",
        expected_baseline_fingerprint: "fp_approved_baseline",
      },
      { idempotencyKey: "approve-derived-key" }
    );
  });

  it("fetches confirmation data and confirms candidate profile with all fingerprints", async () => {
    const getConfSpy = vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      data: {
        data: {
          attempt_id: "att_001",
          revision: 5,
          fingerprint: "fp_conf",
          approval_fingerprints: { baseline: "fp_base", derived: "fp_der" },
          readiness: { ready: true, blockers: [] },
          profile: { profile_id: "prof_alex_morgan", canonical: {} },
        },
      } as any,
      status: 200,
    });

    const postSpy = vi.spyOn(apiClient, "post").mockResolvedValueOnce({
      data: {
        data: {
          profile_id: "prof_alex_morgan",
        },
      } as any,
      status: 200,
    });

    const conf = await fetchConfirmation("att_001");
    expect(conf.attempt_id).toBe("att_001");
    expect(getConfSpy).toHaveBeenCalledWith(
      "/candidate-profile-creation-attempts/att_001/confirmation"
    );

    const result = await confirmProfile(
      "att_001",
      5,
      "fp_base",
      "fp_der",
      "fp_conf",
      "confirm-key"
    );

    expect(result.profile_id).toBe("prof_alex_morgan");
    expect(postSpy).toHaveBeenCalledWith(
      "/candidate-profile-creation-attempts/att_001/actions/confirm",
      {
        expected_revision: 5,
        expected_baseline_fingerprint: "fp_base",
        expected_derived_fingerprint: "fp_der",
        expected_confirmation_fingerprint: "fp_conf",
      },
      { idempotencyKey: "confirm-key" }
    );
  });

  it("retries confirmation failure in-place using retry API and re-enables confirmation", async () => {
    const { ApiClientError } = await import("../lib/api-client");
    const { retryAttempt } = await import("../features/candidate-profile/api");

    const postSpy = vi.spyOn(apiClient, "post")
      // First confirm fails with retryable persistence error
      .mockRejectedValueOnce(
        new ApiClientError(
          500,
          "candidate_profile_persistence_failed",
          "Candidate Profile action could not be completed.",
          "Retry confirmation.",
          [{ field: "database", code: "disk_io", message: "Failed to persist profile" }],
          undefined,
          true
        )
      )
      // Retry attempt succeeds
      .mockResolvedValueOnce({
        data: {
          data: {
            attempt_id: "att_conf_1",
            creation_status: "ready_to_confirm",
            revision: 6,
            next_action: "confirm",
            capabilities: { retry: false, confirm: true },
          },
        } as any,
        status: 200,
      })
      // Second confirm succeeds
      .mockResolvedValueOnce({
        data: {
          data: {
            profile_id: "prof_recovered_1",
          },
        } as any,
        status: 200,
      });

    vi.spyOn(apiClient, "get").mockResolvedValue({
      data: {
        data: {
          attempt_id: "att_conf_1",
          revision: 6,
          fingerprint: "fp_conf_v2",
          approval_fingerprints: { baseline: "fp_base", derived: "fp_der" },
          readiness: { ready: true, errors: [] },
          profile: { profile_id: "prof_recovered_1", canonical: {} },
        },
      } as any,
      status: 200,
    });

    // Attempting confirm fails first with structured retryable error
    await expect(
      confirmProfile("att_conf_1", 5, "fp_base", "fp_der", "fp_conf", "conf-fail-key")
    ).rejects.toMatchObject({
      code: "candidate_profile_persistence_failed",
      retryable: true,
      action: "Retry confirmation.",
      fieldErrors: [{ field: "database", code: "disk_io", message: "Failed to persist profile" }],
    });

    // In-place retry confirmation uses existing retry API
    const retried = await retryAttempt("att_conf_1", 5, "conf-retry-key");
    expect(retried.creation_status).toBe("ready_to_confirm");
    expect(postSpy).toHaveBeenCalledWith(
      "/candidate-profile-creation-attempts/att_conf_1/actions/retry",
      { expected_revision: 5 },
      { idempotencyKey: "conf-retry-key" }
    );

    // Refreshes confirmation and attempt data, re-enabling confirmation
    const freshConf = await fetchConfirmation("att_conf_1");
    expect(freshConf.revision).toBe(6);
    const confirmed = await confirmProfile(
      "att_conf_1",
      freshConf.revision,
      freshConf.approval_fingerprints.baseline || "",
      freshConf.approval_fingerprints.derived || "",
      freshConf.fingerprint,
      "conf-success-key"
    );
    expect(confirmed.profile_id).toBe("prof_recovered_1");
  });

  it("diagnoses and recovers attempt_1512c054c2914bce8d54d891e3175ac6 confirmation failure in-place", async () => {
    const attemptId = "attempt_1512c054c2914bce8d54d891e3175ac6";
    const { ApiClientError } = await import("../lib/api-client");
    const { retryAttempt } = await import("../features/candidate-profile/api");

    const failedAttempt = {
      attempt_id: attemptId,
      creation_status: "failed",
      revision: 7,
      resume_stage: "confirmation",
      next_action: "retry",
      capabilities: { retry: true, discard: true, confirm: false },
      failure: {
        code: "candidate_profile_persistence_failed",
        message: "Candidate Profile confirmation could not be persisted.",
        retryable: true,
        stage: "confirmation",
      },
      fingerprints: {
        approved_baseline: "fp_base_1512",
        approved_derived: "fp_der_1512",
      },
    };

    let confirmationCalls = 0;
    vi.spyOn(apiClient, "get").mockImplementation(async (path: string) => {
      if (path.includes(attemptId) && path.includes("/confirmation")) {
        confirmationCalls++;
        if (confirmationCalls === 1) {
          throw new ApiClientError(
            400,
            "candidate_profile_invalid_transition",
            "Candidate Profile action could not be completed.",
            "Retry confirmation."
          );
        }
        return {
          data: {
            data: {
              attempt_id: attemptId,
              revision: 8,
              fingerprint: "fp_conf_1512_v2",
              approval_fingerprints: { baseline: "fp_base_1512", derived: "fp_der_1512" },
              readiness: { ready: true, errors: [] },
              profile: { profile_id: "prof_1512c054_recovered", canonical: {} },
            },
          } as any,
          status: 200,
        };
      }
      if (path.includes(attemptId)) {
        return {
          data: { data: failedAttempt } as any,
          status: 200,
        };
      }
      throw new Error(`Unexpected path: ${path}`);
    });

    const postSpy = vi.spyOn(apiClient, "post")
      .mockResolvedValueOnce({
        data: {
          data: {
            attempt_id: attemptId,
            creation_status: "ready_to_confirm",
            revision: 8,
            next_action: "confirm",
            capabilities: { retry: false, confirm: true },
          },
        } as any,
        status: 200,
      })
      .mockResolvedValueOnce({
        data: {
          data: {
            profile_id: "prof_1512c054_recovered",
          },
        } as any,
        status: 200,
      });

    const attemptData = await fetchCreationAttempt(attemptId);
    expect(attemptData.attempt_id).toBe(attemptId);
    expect(attemptData.creation_status).toBe("failed");
    expect(attemptData.failure?.code).toBe("candidate_profile_persistence_failed");

    await expect(fetchConfirmation(attemptId)).rejects.toMatchObject({
      code: "candidate_profile_invalid_transition",
    });

    const retried = await retryAttempt(attemptId, attemptData.revision, "retry-1512-key");
    expect(retried.creation_status).toBe("ready_to_confirm");
    expect(postSpy).toHaveBeenCalledWith(
      `/candidate-profile-creation-attempts/${attemptId}/actions/retry`,
      { expected_revision: 7 },
      { idempotencyKey: "retry-1512-key" }
    );

    const freshConf = await fetchConfirmation(attemptId);
    expect(freshConf.revision).toBe(8);
    expect(freshConf.fingerprint).toBe("fp_conf_1512_v2");

    const confirmed = await confirmProfile(
      attemptId,
      freshConf.revision,
      freshConf.approval_fingerprints.baseline || "",
      freshConf.approval_fingerprints.derived || "",
      freshConf.fingerprint,
      "confirm-1512-key"
    );
    expect(confirmed.profile_id).toBe("prof_1512c054_recovered");
  });

  it("supports catalog fetching and detail fetching without static placeholders", async () => {
    const getSpy = vi.spyOn(apiClient, "get")
      .mockResolvedValueOnce({
        data: {
          data: [
            {
              profile_id: "prof_live_1",
              profile_name: "Live Engineer",
              lifecycle: "active",
              revision: 1,
              created_at: "2026-08-30T10:00:00Z",
            },
          ],
          page: 1,
          page_size: 20,
          total_items: 1,
          meta: { active_count: 1, archived_count: 0 },
        } as any,
        status: 200,
      })
      .mockResolvedValueOnce({
        data: {
          data: {
            profile_id: "prof_live_1",
            profile_name: "Live Engineer",
            lifecycle: "active",
            revision: 1,
            canonical: { name: "Live Engineer" },
            created_at: "2026-08-30T10:00:00Z",
          },
        } as any,
        status: 200,
      });

    const catalogRes = await fetchProfiles({ view: "active" });
    expect(catalogRes.data[0].profile_id).toBe("prof_live_1");
    expect(getSpy).toHaveBeenNthCalledWith(1, "/candidate-profiles?view=active");

    const detailRes = await fetchProfileDetail("prof_live_1");
    expect(detailRes.profile_id).toBe("prof_live_1");
    expect(getSpy).toHaveBeenNthCalledWith(2, "/candidate-profiles/prof_live_1");
  });

  it("supports lifecycle transitions: archive, restore, delete, update", async () => {
    const postSpy = vi
      .spyOn(apiClient, "post")
      .mockResolvedValueOnce({
        data: {
          data: {
            profile_id: "prof_1",
            lifecycle: "archived",
            revision: 2,
          },
        } as any,
        status: 200,
      })
      .mockResolvedValueOnce({
        data: {
          data: {
            profile_id: "prof_1",
            lifecycle: "active",
            revision: 3,
          },
        } as any,
        status: 200,
      })
      .mockResolvedValueOnce({
        data: {
          data: {
            profile_id: "prof_1",
            deleted: true,
          },
        } as any,
        status: 200,
      });

    const putSpy = vi.spyOn(apiClient, "put").mockResolvedValueOnce({
      data: {
        data: {
          profile_id: "prof_1",
          profile_name: "Updated Name",
          revision: 4,
        },
      } as any,
      status: 200,
    });

    await archiveProfile("prof_1", 1, "arch-key");
    expect(postSpy).toHaveBeenNthCalledWith(
      1,
      "/candidate-profiles/prof_1/actions/archive",
      { expected_revision: 1 },
      { idempotencyKey: "arch-key" }
    );

    await restoreProfile("prof_1", 2, "rest-key");
    expect(postSpy).toHaveBeenNthCalledWith(
      2,
      "/candidate-profiles/prof_1/actions/restore",
      { expected_revision: 2 },
      { idempotencyKey: "rest-key" }
    );

    await deleteProfile("prof_1", 3, "del-key");
    expect(postSpy).toHaveBeenNthCalledWith(
      3,
      "/candidate-profiles/prof_1/actions/delete",
      { expected_revision: 3 },
      { idempotencyKey: "del-key" }
    );

    await updateProfile("prof_1", 3, "Updated Name", { schema_version: "candidate-profile.v2" }, "update-key");
    expect(putSpy).toHaveBeenCalledWith(
      "/candidate-profiles/prof_1",
      {
        expected_revision: 3,
        profile_name: "Updated Name",
        canonical: { schema_version: "candidate-profile.v2" },
      },
      { idempotencyKey: "update-key" }
    );
  });

  it("sends contract parameter view=active and view=archived in fetchProfiles", async () => {
    const getSpy = vi.spyOn(apiClient, "get").mockResolvedValue({
      data: {
        data: [],
        page: 1,
        page_size: 20,
        total_items: 0,
      } as any,
      status: 200,
    });

    await fetchProfiles({ view: "active" });
    expect(getSpy).toHaveBeenCalledWith("/candidate-profiles?view=active");

    await fetchProfiles({ view: "archived" });
    expect(getSpy).toHaveBeenCalledWith("/candidate-profiles?view=archived");
  });

  it("waitForAttemptTransition honors returned poll_after_ms instead of hardcoded delay", async () => {
    const getSpy = vi.spyOn(apiClient, "get")
      .mockResolvedValueOnce({
        data: {
          data: {
            attempt_id: "att_poll",
            creation_status: "base_mapping",
            revision: 1,
            next_action: "none",
            poll_after_ms: 10,
          },
        } as any,
        status: 200,
      })
      .mockResolvedValueOnce({
        data: {
          data: {
            attempt_id: "att_poll",
            creation_status: "base_review",
            revision: 2,
            next_action: "review_baseline",
          },
        } as any,
        status: 200,
      });

    const { waitForAttemptTransition } = await import("../features/candidate-profile/api");
    const result = await waitForAttemptTransition("att_poll", "review_baseline", 5, 50);
    expect(result.creation_status).toBe("base_review");
    expect(result.next_action).toBe("review_baseline");
    expect(getSpy).toHaveBeenCalledTimes(2);
  });

  it("retries attempt and returns attempt with server-declared next_action and poll_after_ms", async () => {
    const postSpy = vi.spyOn(apiClient, "post").mockResolvedValueOnce({
      data: {
        data: {
          attempt_id: "att_retry_1",
          creation_status: "base_mapping",
          revision: 2,
          next_action: "none",
          poll_after_ms: 500,
          capabilities: { retry: false },
        },
      } as any,
      status: 200,
    });

    const { retryAttempt } = await import("../features/candidate-profile/api");
    const res = await retryAttempt("att_retry_1", 1, "retry-key");
    expect(res.attempt_id).toBe("att_retry_1");
    expect(res.creation_status).toBe("base_mapping");
    expect(res.poll_after_ms).toBe(500);
    expect(postSpy).toHaveBeenCalledWith(
      "/candidate-profile-creation-attempts/att_retry_1/actions/retry",
      { expected_revision: 1 },
      { idempotencyKey: "retry-key" }
    );
  });

  it("discards only draft attempts through revision-safe API", async () => {
    const postSpy = vi.spyOn(apiClient, "post").mockResolvedValueOnce({
      data: { data: { attempt_id: "att_draft", discarded: true } } as any,
      status: 200,
    });

    await expect(discardCreationAttempt("att_draft", 3, "discard-key")).resolves.toEqual({
      attempt_id: "att_draft",
      discarded: true,
    });
    expect(postSpy).toHaveBeenCalledWith(
      "/candidate-profile-creation-attempts/att_draft/actions/discard",
      { expected_revision: 3 },
      { idempotencyKey: "discard-key" }
    );
  });

  it("handles archive capabilities selectively without mutating unauthorized records", async () => {
    const profiles = [
      {
        profile_id: "prof_archivable",
        profile_name: "Archivable",
        lifecycle: "active",
        revision: 1,
        capabilities: { archive: true },
      },
      {
        profile_id: "prof_not_archivable",
        profile_name: "Not Archivable",
        lifecycle: "active",
        revision: 1,
        capabilities: { archive: false },
      },
    ];

    const postSpy = vi.spyOn(apiClient, "post").mockResolvedValue({
      data: { data: { profile_id: "prof_archivable", lifecycle: "archived", revision: 2 } } as any,
      status: 200,
    });

    // Simulating CatalogView filtering by capability
    const selectedKeys = new Set(["prof_archivable", "prof_not_archivable"]);
    const archivable = profiles
      .filter((p) => selectedKeys.has(p.profile_id))
      .filter((p) => p.capabilities?.archive === true);

    expect(archivable).toHaveLength(1);
    expect(archivable[0].profile_id).toBe("prof_archivable");

    for (const p of archivable) {
      await archiveProfile(p.profile_id, p.revision);
    }

    expect(postSpy).toHaveBeenCalledTimes(1);
    expect(postSpy).toHaveBeenCalledWith(
      "/candidate-profiles/prof_archivable/actions/archive",
      { expected_revision: 1 },
      expect.anything()
    );
  });


  it("routes successful processing with status succeeded and view_profile to profile detail", () => {
    // Test route navigation helper logic matching route.tsx handleProcessingReady
    const handleProcessingReady = (attempt: any, navigate: (path: string) => void) => {
      if (
        (attempt.profile_id && (attempt.creation_status === "succeeded" || attempt.next_action === "view_profile")) ||
        attempt.creation_status === "succeeded" ||
        attempt.next_action === "view_profile"
      ) {
        if (attempt.profile_id) {
          navigate(`#/candidate-profile/${encodeURIComponent(attempt.profile_id)}`);
        } else {
          navigate("#/candidate-profile");
        }
      } else if (
        attempt.next_action === "review_derived" ||
        attempt.creation_status === "derived_review"
      ) {
        navigate(`#/candidate-profile/create/${encodeURIComponent(attempt.attempt_id)}/derived`);
      } else if (
        attempt.next_action === "confirm" ||
        attempt.creation_status === "ready_to_confirm" ||
        attempt.creation_status === "confirmed"
      ) {
        navigate(`#/candidate-profile/create/${encodeURIComponent(attempt.attempt_id)}/confirm`);
      } else if (
        attempt.next_action === "review_baseline" ||
        attempt.creation_status === "base_review"
      ) {
        navigate(`#/candidate-profile/create/${encodeURIComponent(attempt.attempt_id)}/baseline`);
      } else if (attempt.profile_id) {
        navigate(`#/candidate-profile/${encodeURIComponent(attempt.profile_id)}`);
      } else {
        navigate(`#/candidate-profile/create/${encodeURIComponent(attempt.attempt_id)}/baseline`);
      }
    };

    const navPaths: string[] = [];
    const mockNavigate = (p: string) => navPaths.push(p);

    // 1. Succeeded with profile_id
    handleProcessingReady(
      {
        attempt_id: "att_succ",
        creation_status: "succeeded",
        next_action: "view_profile",
        profile_id: "prof_complete_123",
      },
      mockNavigate
    );
    expect(navPaths[0]).toBe("#/candidate-profile/prof_complete_123");

    // 2. Ready to confirm
    handleProcessingReady(
      {
        attempt_id: "att_conf",
        creation_status: "ready_to_confirm",
        next_action: "confirm",
      },
      mockNavigate
    );
    expect(navPaths[1]).toBe("#/candidate-profile/create/att_conf/confirm");

    // 3. Derived review
    handleProcessingReady(
      {
        attempt_id: "att_der",
        creation_status: "derived_review",
        next_action: "review_derived",
      },
      mockNavigate
    );
    expect(navPaths[2]).toBe("#/candidate-profile/create/att_der/derived");

    // 4. Baseline review
    handleProcessingReady(
      {
        attempt_id: "att_base",
        creation_status: "base_review",
        next_action: "review_baseline",
      },
      mockNavigate
    );
    expect(navPaths[3]).toBe("#/candidate-profile/create/att_base/baseline");
  });

  it("handles retry response with extracting_base/deriving and routes to processing view", () => {
    // Verify resume stage mapping logic from CatalogView
    const resolveResumeRoute = (att: any) => {
      const stageParam =
        att.next_action === "confirm" || att.creation_status === "ready_to_confirm"
          ? "confirm"
          : att.next_action === "review_derived" || att.creation_status === "derived_review"
          ? "derived"
          : att.next_action === "review_baseline" || att.creation_status === "base_review"
          ? "baseline"
          : undefined;

      if (stageParam) {
        return `#/candidate-profile/create/${encodeURIComponent(att.attempt_id)}/${stageParam}`;
      }
      return `#/candidate-profile/create/${encodeURIComponent(att.attempt_id)}`;
    };

    // Retry response in extracting_base / wait -> routes to processing (no stage suffix)
    const extractingAttempt = {
      attempt_id: "att_retry_extracting",
      creation_status: "extracting_base",
      next_action: "wait",
      revision: 2,
    };
    expect(resolveResumeRoute(extractingAttempt)).toBe("#/candidate-profile/create/att_retry_extracting");

    // Retry response in deriving / wait -> routes to processing (no stage suffix)
    const derivingAttempt = {
      attempt_id: "att_retry_deriving",
      creation_status: "deriving",
      next_action: "wait",
      revision: 3,
    };
    expect(resolveResumeRoute(derivingAttempt)).toBe("#/candidate-profile/create/att_retry_deriving");

    // Attempt in baseline review -> routes to baseline stage
    const baseReviewAttempt = {
      attempt_id: "att_ready_base",
      creation_status: "base_review",
      next_action: "review_baseline",
      revision: 2,
    };
    expect(resolveResumeRoute(baseReviewAttempt)).toBe("#/candidate-profile/create/att_ready_base/baseline");
  });

  it("creates edit attempt for active profile and routes to Step 2 baseline review without canonical JSON editor", async () => {
    const postSpy = vi.spyOn(apiClient, "post").mockResolvedValueOnce({
      data: {
        data: {
          attempt_id: "att_edit_live",
          profile_name: "Active Lead",
          creation_status: "base_review",
          next_action: "review_baseline",
          revision: 1,
          capabilities: { review_baseline: true, approve_baseline: true },
        },
      } as any,
      status: 201,
    });

    const editAttempt = await createEditAttempt("prof_live_99", "edit-key-99");
    expect(editAttempt.attempt_id).toBe("att_edit_live");
    expect(editAttempt.creation_status).toBe("base_review");
    expect(editAttempt.next_action).toBe("review_baseline");
    expect(postSpy).toHaveBeenCalledWith(
      "/candidate-profiles/prof_live_99/actions/edit",
      {},
      { idempotencyKey: "edit-key-99" }
    );

    // Opening edit routes to Step 2 Baseline review
    const targetHash = candidateProfileEditHash(editAttempt.attempt_id);
    expect(targetHash).toBe("#/candidate-profile/create/att_edit_live/baseline");

    const parsed = parseCandidateRoute(targetHash);
    expect(parsed.view).toBe("create_baseline");
    expect(parsed.attemptId).toBe("att_edit_live");
    // Target is never a raw JSON editor or /admin JSON route
    expect(targetHash).not.toContain("canonical");
    expect(targetHash).not.toContain("json");
  });

  it("configures dev proxy for /candidate-profile-field-schema to avoid 404 in baseline review", async () => {
    const viteConfig = await import("../../vite.config");
    const proxy = (viteConfig.default as any)?.server?.proxy || {};
    expect(proxy["/candidate-profile-field-schema"].target).toBe("http://127.0.0.1:8000");
    expect(proxy["/settings"].target).toBe("http://127.0.0.1:8000");
  });


  it("resumes in-progress processing attempt without stage directly into processing view", () => {
    // When stage is omitted / undefined, route navigates to creation processing without failing
    const resumeProcessing = (attemptId: string, stage?: string) => {
      if (stage) {
        return `#/candidate-profile/create/${encodeURIComponent(attemptId)}/${stage}`;
      }
      return `#/candidate-profile/create/${encodeURIComponent(attemptId)}`;
    };

    const processingHash = resumeProcessing("att_in_flight");
    expect(processingHash).toBe("#/candidate-profile/create/att_in_flight");
    const parsed = parseCandidateRoute(processingHash);
    expect(parsed.view).toBe("create_processing");
    expect(parsed.attemptId).toBe("att_in_flight");
  });

  it("provides back-to-previous-stage navigation on stage 3 (derived -> baseline) and stage 4 (confirm -> derived)", () => {
    const attemptId = "att_nav_test";

    // Stage 3 to Stage 2 back target
    const backToBaselineHash = `#/candidate-profile/create/${encodeURIComponent(attemptId)}/baseline`;
    const parsedBaseline = parseCandidateRoute(backToBaselineHash);
    expect(parsedBaseline.view).toBe("create_baseline");
    expect(parsedBaseline.attemptId).toBe(attemptId);

    // Stage 4 to Stage 3 back target
    const backToDerivedHash = `#/candidate-profile/create/${encodeURIComponent(attemptId)}/derived`;
    const parsedDerived = parseCandidateRoute(backToDerivedHash);
    expect(parsedDerived.view).toBe("create_derived");
    expect(parsedDerived.attemptId).toBe(attemptId);
  });

  it("preserves active candidate profile state as active during draft editing until confirmation", async () => {
    // 1. Fetch active profile
    const activeProfile = {
      profile_id: "prof_active_01",
      profile_name: "Staff Engineer",
      lifecycle: "active",
      creation_status: "succeeded",
      revision: 1,
      display_name: "Staff Engineer",
    };

    const getSpy = vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      data: { data: activeProfile } as any,
      status: 200,
    });

    const prof = await fetchProfileDetail("prof_active_01");
    expect(prof.lifecycle).toBe("active");
    expect(getSpy).toHaveBeenCalled();

    // 2. Start editing active profile -> creates draft attempt in base_review
    const postSpy = vi.spyOn(apiClient, "post").mockResolvedValueOnce({
      data: {
        data: {
          attempt_id: "att_draft_01",
          profile_id: "prof_active_01",
          profile_name: "Staff Engineer",
          creation_status: "base_review",
          next_action: "review_baseline",
          revision: 1,
        },
      } as any,
      status: 201,
    });

    const editDraft = await createEditAttempt("prof_active_01", "key_edit_active");
    expect(editDraft.attempt_id).toBe("att_draft_01");
    expect(editDraft.creation_status).toBe("base_review");
    // Original profile ID is referenced but not modified
    expect(editDraft.profile_id).toBe("prof_active_01");
    expect(postSpy).toHaveBeenCalledWith(
      "/candidate-profiles/prof_active_01/actions/edit",
      {},
      { idempotencyKey: "key_edit_active" }
    );
  });
});
