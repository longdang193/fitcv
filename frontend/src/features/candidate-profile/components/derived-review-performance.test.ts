import { describe, expect, it } from "vitest";
import { ApiClientError } from "../../../lib/api-client";
import { normalizeCandidateProfileReviewOperations } from "../api";
import reviewSource from "./DerivedReviewStep.tsx?raw";
import {
  getDerivedReviewRequestErrorMessage,
  getVisibleEvidenceChoices,
  updateDerivedClaimDocument,
} from "./DerivedReviewStep";

describe("derived review performance and request errors", () => {
  it("updates one claim while retaining unrelated claim and evidence object identities", () => {
    const claims = Array.from({ length: 1_000 }, (_, index) => ({
      id: `claim_${index}`,
      name: `Claim ${index}`,
      evidence_refs: [],
    }));
    const unrelatedSection = [{ id: "other_1", evidence: [{ id: "source_1" }] }];
    const document = { skills: claims, experiences: unrelatedSection };

    const updated = updateDerivedClaimDocument(document, "skills", "claim_500", "name", "Updated claim");

    expect(updated).not.toBe(document);
    expect(updated.skills).not.toBe(claims);
    expect(updated.skills[500]).toEqual({ id: "claim_500", name: "Updated claim", evidence_refs: [] });
    expect(updated.skills[499]).toBe(claims[499]);
    expect(updated.skills[501]).toBe(claims[501]);
    expect(updated.experiences).toBe(unrelatedSection);
  });

  it("mounts evidence choices only for the open claim and retains valid refs for save operations", () => {
    const evidence = Array.from({ length: 5_000 }, (_, index) => ({
      id: `ev_${index}`,
      section: "experiences",
      parentTitle: `Role ${index}`,
    }));
    const claims = Array.from({ length: 1_000 }, (_, index) => ({
      id: `claim_${index}`,
      evidence_refs: [`ev_${index}`, `ev_${index + 1}`],
    }));
    const initialChoiceCount = claims.reduce(
      (count) => count + getVisibleEvidenceChoices(evidence, false).length,
      0
    );
    expect(initialChoiceCount).toBe(0);
    expect(getVisibleEvidenceChoices(evidence, true)).toBe(evidence);

    const updated = updateDerivedClaimDocument(
      { skills: [{ id: "skill_1", evidence_refs: ["ev_2"] }] },
      "skills",
      "skill_1",
      "evidence_refs",
      ["ev_2", "ev_4999"]
    );
    expect(updated.skills[0].support_status).toBe("supported");
    const reduced = updateDerivedClaimDocument(
      updated,
      "skills",
      "skill_1",
      "evidence_refs",
      ["ev_4999"]
    );
    expect(reduced.skills[0].evidence_refs).toEqual(["ev_4999"]);
    expect(normalizeCandidateProfileReviewOperations([
      { operation: "replace", path: "/skills/skill_1/evidence_refs", value: updated.skills[0].evidence_refs },
      { operation: "replace", path: "/skills/skill_1/name", value: "Updated skill" },
    ])).toEqual([
      { operation: "replace", path: "/skills/skill_1/evidence_refs", value: ["ev_2", "ev_4999"] },
      { operation: "replace", path: "/skills/skill_1/name", value: "Updated skill" },
    ]);
  });

  it("uses native button and checkbox controls that support keyboard interaction", () => {
    expect(reviewSource).toContain('type="button"');
    expect(reviewSource).toContain("aria-expanded={pickerOpen}");
    expect(reviewSource).toContain('type="checkbox"');
    expect(reviewSource).toContain("pickerOpen && <div");
    expect(reviewSource).toContain("onRetry={loadReview}");
    expect(reviewSource).toContain("onClick={() => flushOperations()}");
  });

  it("describes a fetch rejection without inventing an HTTP status or server cause", () => {
    const message = getDerivedReviewRequestErrorMessage(
      new TypeError("Failed to fetch"),
      "Could not load review.",
      "GET",
      "/candidate-profile-creation-attempts/att_1/derived"
    );
    expect(message).toContain("could not reach the server");
    expect(message).not.toMatch(/\b(4\d\d|5\d\d)\b|server error|timeout/i);
  });

  it("does not report arbitrary post-response TypeErrors as connectivity failures", () => {
    expect(getDerivedReviewRequestErrorMessage(
      new TypeError("Cannot read properties of undefined"),
      "Could not load review.",
      "GET",
      "/candidate-profile-creation-attempts/att_1/derived"
    )).toBe("Could not load review.");
  });

  it("preserves HTTP error messages and actions from the shared request handler", () => {
    expect(getDerivedReviewRequestErrorMessage(
      new ApiClientError(503, "review_unavailable", "Review service unavailable.", "Retry the save."),
      "Could not save review.",
      "PATCH",
      "/candidate-profile-creation-attempts/att_1/derived"
    )).toBe("Review service unavailable. Retry the save.");
  });
});
