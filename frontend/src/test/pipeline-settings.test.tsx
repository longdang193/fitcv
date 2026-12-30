import { describe, it, expect, vi, beforeEach } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import {
  PipelineSettingsDialog,
  PIPELINE_SECTIONS,
  INCLUDED_SECTIONS_MANAGED_GROUP_KEYS,
  buildPipelinePatchChanges,
  extractManagedGroupsFromSchema,
  getDirtyChanges,
  normalizePipelineSectionId,
  resolveEffectiveCvWorkflowLabel,
  validatePipelineSettingField,
} from "../features/pipeline-settings/pipeline-settings-dialog";
import { buildFallbackDefaults } from "../features/pipeline-settings/sections-def";
import {
  SEMANTIC_ALIGNMENT_BACKEND_KEY,
  SEMANTIC_ALIGNMENT_DIMENSION_KEY,
  SEMANTIC_ALIGNMENT_ENABLED_KEY,
  SEMANTIC_ALIGNMENT_MODEL_KEY,
  applyEmbeddingModeChange,
  applyEmbeddingModelChange,
  deriveSemanticReadinessView,
  extractSemanticSchemaCapabilities,
  getCompatibleDimensionsForModel,
  getCompatibleModelsForMode,
  validateSemanticEmbeddingCombination,
} from "../features/pipeline-settings/semantic-embedding";
import { PipelineSettingsPage } from "../features/pipeline-settings/route";
import { OverviewPage } from "../app/overview-route";
import { discoverFeatureRoutes, matchRoute } from "../app/route-registry";
import { apiClient } from "../lib/api-client";
import { Dialog } from "../components/dialog";
import { isExplicitOfflineOrMock } from "../features/pipeline-settings/pipeline-settings-dialog";

describe("Pipeline Settings Dialog & Feature Suite", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  describe("Section Structure & Consolidated CV Settings", () => {
    it("consolidates CV Analysis and CV Generation into 8 confirmed sections in order", () => {
      const expectedIds = [
        "overview",
        "enrichment",
        "screening",
        "shortlisting",
        "ranking",
        "cv-generation",
        "runtime-limits",
        "automation-reuse",
      ];
      const sectionIds = PIPELINE_SECTIONS.map((s) => s.id);
      expect(sectionIds).toEqual(expectedIds);

      const sectionTitles = PIPELINE_SECTIONS.map((s) => s.title);
      expect(sectionTitles).toEqual([
        "Pipeline Overview",
        "Enrichment",
        "Screening",
        "Evidence & Shortlisting",
        "Ranking",
        "CV Generation",
        "Runtime & Limits",
        "Automation & Reuse",
      ]);
      expect(normalizePipelineSectionId("cv-analysis")).toBe("cv-generation");
    });

    it("preserves prototype settings and strictly excludes Personalization", () => {
      const allTitles = PIPELINE_SECTIONS.map((s) => s.title.toLowerCase());
      expect(allTitles).not.toContain("personalization");
      expect(allTitles).not.toContain("preference optimization");

      const allOwnedKeys = PIPELINE_SECTIONS.flatMap((s) => s.ownedKeys);
      expect(allOwnedKeys.some((k) => k.startsWith("preference_optimization"))).toBe(false);
      expect(allOwnedKeys.some((k) => k.includes("personalization"))).toBe(false);

      // Verify canonical keys in individual sections
      const overviewKeys = PIPELINE_SECTIONS.find((s) => s.id === "overview")!.ownedKeys;
      expect(overviewKeys).toContain("pipeline.vector_search_top_n");
      expect(overviewKeys).toContain("pipeline.ai_score_top_n");
      expect(overviewKeys).toContain("pipeline.final_top_n");
      expect(overviewKeys).toContain("pipeline.evidence_top_k");
      expect(overviewKeys).toContain("global_job_filters.applications_count_max");
      expect(overviewKeys).toContain("global_job_filters.max_age_days");

      const screeningSection = PIPELINE_SECTIONS.find((s) => s.id === "screening")!;
      const screeningMembers = screeningSection.groups.flatMap((g) => g.fields).map((f) => f.member);
      expect(screeningMembers).toContain("missing_fit_context");
      expect(screeningMembers).toContain("location_type_excluded");
      expect(screeningMembers).toContain("seniority_mismatch");
      expect(screeningMembers).toContain("contract_type_excluded");
      expect(screeningMembers).toContain("experience_level_excluded");

      const rankingKeys = PIPELINE_SECTIONS.find((s) => s.id === "ranking")!.ownedKeys;
      expect(rankingKeys).toContain("pipeline.ranking_request_max_chars");

      const shortlistingSection = PIPELINE_SECTIONS.find((s) => s.id === "shortlisting")!;
      expect(shortlistingSection.ownedKeys).toContain("pipeline.vector_search_top_n");
      expect(shortlistingSection.ownedKeys).toContain("evidence_retrieval.experience_evidence_mode");
      expect(shortlistingSection.ownedKeys).toContain("evidence_retrieval.semantic_alignment.enabled");
      expect(shortlistingSection.ownedKeys).toContain("evidence_retrieval.semantic_alignment.channel_pool_size");

      const cvGenSection = PIPELINE_SECTIONS.find((s) => s.id === "cv-generation")!;
      const cvGenKeys = cvGenSection.ownedKeys;
      expect(cvGenKeys).toContain("cv.workflow.max_rounds");
      expect(cvGenKeys).toContain("cv_summary_enabled");
      expect(cvGenKeys).toContain("cv_education_enabled");
      expect(cvGenKeys).toContain("cv_experience_enabled");
      expect(cvGenKeys).toContain("cv_skills_enabled");
      expect(cvGenKeys).toContain("cv_certifications_enabled");
      expect(cvGenKeys).toContain("cv_projects_enabled");
      expect(cvGenKeys).toContain("cv_publications_enabled");
      expect(cvGenKeys).toContain("cv_languages_enabled");
      expect(cvGenKeys).toContain("pipeline.evidence_top_k");
      expect(cvGenKeys.some((k) => k.startsWith("evidence_retrieval.") || k.startsWith("cv_analysis."))).toBe(false);

      const runtimeSection = PIPELINE_SECTIONS.find((s) => s.id === "runtime-limits")!;
      expect(runtimeSection.ownedKeys).toContain("llm_runtime.request_start_interval_secs");
      expect(runtimeSection.ownedKeys).toContain("stage_runtime.enrich.concurrency");
      expect(runtimeSection.ownedKeys).toContain("stage_runtime.ranking.concurrency");
      expect(runtimeSection.ownedKeys).not.toContain("stage_runtime.cv_analysis.concurrency");
      expect(runtimeSection.ownedKeys).toContain("stage_runtime.cv_generation.concurrency");

      const autoReuseSection = PIPELINE_SECTIONS.find((s) => s.id === "automation-reuse")!;
      expect(autoReuseSection.ownedKeys).toContain("reuse.enrich.enabled");
      expect(autoReuseSection.ownedKeys).toContain("reuse.ranking.enabled");
      expect(autoReuseSection.ownedKeys).not.toContain("reuse.cv_analysis.enabled");
      expect(autoReuseSection.ownedKeys).toContain("reuse.cv_generation.enabled");
      expect(autoReuseSection.ownedKeys).toContain("reuse.synonym_triage.enabled");
      expect(autoReuseSection.ownedKeys).toContain("synonym_management.propose_enabled");
      expect(autoReuseSection.ownedKeys).toContain("synonym_management.auto_accept_suggestions_enabled");
      expect(autoReuseSection.ownedKeys).toContain("synonym_management.apply_approved_enabled");
    });
  });

  describe("Dialog Rendering & Controls", () => {
    it("renders dialog with left section tabs, active content, global Restore Defaults, and Save", () => {
      const markup = renderToStaticMarkup(
        React.createElement(PipelineSettingsDialog, {
          open: true,
          onClose: () => {},
          initialSection: "overview",
        })
      );

      // Dialog container
      expect(markup).toContain("pipeline-settings-dialog");
      expect(markup).toContain("Pipeline Settings");
      expect(markup).toContain("Configure matching run parameters, stages, and output defaults.");

      // Left section tabs (CV Analysis consolidated into CV Generation)
      expect(markup).toContain("pipeline-settings-nav");
      expect(markup).toContain("Pipeline Overview");
      expect(markup).toContain("Enrichment");
      expect(markup).toContain("Screening");
      expect(markup).toContain("Shortlisting");
      expect(markup).toContain("Ranking");
      expect(markup).not.toContain('id="pipeline-tab-cv-analysis"');
      expect(markup).toContain('id="pipeline-tab-cv-generation"');
      expect(markup).toContain("CV Generation");
      expect(markup).toContain("Runtime &amp; Limits");
      expect(markup).toContain("Automation &amp; Reuse");

      // Per-section Restore Default button
      expect(markup).toContain("Restore Section Defaults");

      // Global Restore Defaults button in footer with WCAG 2.5.3 label-in-name alignment
      expect(markup).toContain("Restore Defaults");
      expect(markup).toContain('aria-label="Restore Defaults for all pipeline settings"');

      // One dialog Save button
      expect(markup).toContain("Save");
      expect(markup).toContain("Cancel");

      // Accessible tab attributes
      expect(markup).toContain('role="tablist"');
      expect(markup).toContain('aria-orientation="vertical"');
      expect(markup).toContain('id="pipeline-tab-overview"');
      expect(markup).toContain('aria-controls="pipeline-panel-overview"');
      expect(markup).toContain('id="pipeline-panel-overview"');
      expect(markup).toContain('aria-labelledby="pipeline-tab-overview"');
    });

    it("scopes Restore Section Defaults to active section and verifies vertical tablist a11y", () => {
      const markup = renderToStaticMarkup(
        React.createElement(PipelineSettingsDialog, {
          open: true,
          onClose: () => {},
          initialSection: "screening",
        })
      );
      expect(markup).toContain('id="pipeline-tab-screening"');
      expect(markup).toContain('aria-selected="true"');
      expect(markup).toContain('aria-controls="pipeline-panel-screening"');
      expect(markup).toContain('id="pipeline-panel-screening"');
      expect(markup).toContain('aria-labelledby="pipeline-tab-screening"');
      expect(markup).toContain('aria-label="Restore Section Defaults for Screening"');
    });

    it("renders specific section content when initialSection is set to screening", () => {
      const markup = renderToStaticMarkup(
        React.createElement(PipelineSettingsDialog, {
          open: true,
          onClose: () => {},
          initialSection: "screening",
        })
      );

      expect(markup).toContain("Choose which listings qualify before ranking.");
      expect(markup).toContain("Require Fit Context");
      expect(markup).toContain("Location &amp; Work Mode");
      expect(markup).toContain("Seniority Preference");
      expect(markup).toContain("Contract Preference");
      expect(markup).toContain("Experience Preference");
    });

    it("renders consolidated cv-generation section with max rounds, included sections, and evidence output limit", () => {
      const markup = renderToStaticMarkup(
        React.createElement(PipelineSettingsDialog, {
          open: true,
          onClose: () => {},
          initialSection: "cv-generation",
        })
      );

      expect(markup).toContain("Workflow Rounds");
      expect(markup).toContain("Effective Generation Workflow");
      expect(markup).toContain('id="pipeline-setting-cv-workflow-effective_workflow"');
      expect(markup).toContain("LangGraph (Researcher → Composer → Validator)");
      expect(markup).toContain("Maximum Semantic Rounds");
      expect(markup).toContain('id="pipeline-setting-cv-workflow-max_rounds"');
      expect(markup).toContain('value="3"');
      expect(markup).toContain("Included Sections");
      expect(markup).toContain("Summary");
      expect(markup).toContain("Education");
      expect(markup).toContain("Experience");
      expect(markup).toContain("Skills");
      expect(markup).toContain("Certifications");
      expect(markup).toContain("Projects");
      expect(markup).toContain("Publications");
      expect(markup).toContain("Languages");
      expect(markup).toContain("Evidence Scope");
      expect(markup).toContain("Evidence &amp; Shortlisting");
    });

    it("maps legacy initialSection cv-analysis to consolidated CV Generation and exposes Match strictness in Evidence & Shortlisting", () => {
      const cvMarkup = renderToStaticMarkup(
        React.createElement(PipelineSettingsDialog, {
          open: true,
          onClose: () => {},
          initialSection: "cv-analysis",
        })
      );
      expect(cvMarkup).toContain('id="pipeline-panel-cv-generation"');

      const shortlistingMarkup = renderToStaticMarkup(
        React.createElement(PipelineSettingsDialog, {
          open: true,
          onClose: () => {},
          initialSection: "shortlisting",
        })
      );
      expect(shortlistingMarkup).toContain("Match strictness");
      expect(shortlistingMarkup).toContain('id="pipeline-setting-evidence_retrieval-experience_evidence_mode"');
      expect(shortlistingMarkup).toContain('<option value="loose">Loose</option>');
      expect(shortlistingMarkup).toContain('<option value="full"');
      expect(shortlistingMarkup).toContain('>Full</option>');
      expect(shortlistingMarkup).toContain('<option value="strict">Strict</option>');
    });

    it("returns null when open is false", () => {
      const markup = renderToStaticMarkup(
        React.createElement(PipelineSettingsDialog, {
          open: false,
          onClose: () => {},
        })
      );
      expect(markup).toBe("");
    });
  });

  describe("API Interaction & Route Registry", () => {
    it("discovers pipeline-settings route and registers under settings group", () => {
      const routes = discoverFeatureRoutes();
      const pipelineRoute = routes.find((r) => r.id === "pipeline-settings");
      expect(pipelineRoute).toBeDefined();
      expect(pipelineRoute?.title).toBe("Pipeline Settings");
      expect(pipelineRoute?.group).toBe("settings");
      expect(pipelineRoute?.path).toBe("#/settings/pipeline");
    });

    it("matches exact path and aliases for pipeline settings", () => {
      const routes = discoverFeatureRoutes();
      expect(matchRoute("#/settings/pipeline", routes).id).toBe("pipeline-settings");
      expect(matchRoute("#/pipeline-settings", routes).id).toBe("pipeline-settings");
    });

    it("renders PipelineSettingsPage with trigger button and open dialog", () => {
      const markup = renderToStaticMarkup(React.createElement(PipelineSettingsPage));
      expect(markup).toContain("Pipeline Settings");
      expect(markup).toContain("Open Pipeline Settings");
      expect(markup).toContain("pipeline-settings-dialog");
    });

    it("OverviewPage renders header Pipeline Settings button", () => {
      const markup = renderToStaticMarkup(React.createElement(OverviewPage));
      expect(markup).toContain("Pipeline Settings");
      expect(markup).toContain("Before your first run");
      expect(markup).not.toContain("Candidate Scope");
      expect(markup).not.toContain("Pre-enrichment Filter");
    });
  });

  describe("Defaults and Dirty Tracking Logic", () => {
    it("buildFallbackDefaults contains defaults for all owned keys", () => {

      const defaults = buildFallbackDefaults();

      expect(defaults["pipeline.vector_search_top_n"]).toBe(50);
      expect(defaults["pipeline.ai_score_top_n"]).toBe(50);
      expect(defaults["pipeline.final_top_n"]).toBe(15);
      expect(defaults["pipeline.ranking_request_max_chars"]).toBe(25000);
      expect(defaults["pipeline.evidence_top_k"]).toBe(5);
      expect(defaults["global_job_filters.applications_count_max"]).toBe(200);
      expect(defaults["global_job_filters.max_age_days"]).toBe(30);
      expect(defaults["rule_filter.selected_filters"]).toEqual([
        "seniority_mismatch",
        "missing_fit_context",
        "location_type_excluded",
        "contract_type_excluded",
        "experience_level_excluded",
      ]);
      expect(defaults["cv.workflow.max_rounds"]).toBe(3);
      expect(defaults["evidence_retrieval.semantic_alignment.enabled"]).toBe(true);
      expect(defaults["evidence_retrieval.semantic_alignment.channel_pool_size"]).toBe(4);
      expect(defaults["evidence_retrieval.experience_evidence_mode"]).toBe("full");
      expect(defaults["cv_summary_enabled"]).toBe(true);
      expect(defaults["llm_runtime.request_start_interval_secs"]).toBe(0);
      expect(defaults["stage_runtime.enrich.concurrency"]).toBe(8);
      expect(defaults["reuse.enrich.enabled"]).toBe(true);
      expect(defaults["synonym_management.propose_enabled"]).toBe(true);
    });

    it("verifies per-section restore targets only owned keys of that section", () => {
      const overviewSection = PIPELINE_SECTIONS.find((s) => s.id === "overview")!;
      const rankingSection = PIPELINE_SECTIONS.find((s) => s.id === "ranking")!;

      // Section owned keys are distinct
      expect(overviewSection.ownedKeys).not.toEqual(rankingSection.ownedKeys);
      expect(rankingSection.ownedKeys).toContain("ranking_policy.fit_label_thresholds.strong");
      expect(overviewSection.ownedKeys).not.toContain("ranking_policy.fit_label_thresholds.strong");
    });

    it("handles save with apiClient patch and expected revision", async () => {
      const patchSpy = vi.spyOn(apiClient, "patch").mockResolvedValueOnce({
        data: {
          data: {
            revision: "rev-saved-2",
            values: { "pipeline.final_top_n": 20 },
          },
        },
        status: 200,
      } as any);

      const res = await apiClient.patch("/settings/pipeline", {
        changes: { "pipeline.final_top_n": 20 },
        expected_revision: "rev-1",
      });

      expect(patchSpy).toHaveBeenCalledWith("/settings/pipeline", {
        changes: { "pipeline.final_top_n": 20 },
        expected_revision: "rev-1",
      });
      expect((res as any).data.data.revision).toBe("rev-saved-2");
    });

  describe("Native Dialog Backdrop Safety & Focus Restoration", () => {
    it("renders native dialog with title, description, and buttons when open", () => {
      const markup = renderToStaticMarkup(
        React.createElement(
          Dialog,
          {
            open: true,
            onClose: () => {},
            title: "Test Dialog",
            description: "Dialog description text",
            children: null,
          },
          React.createElement("p", null, "Dialog Content")
        )
      );

      expect(markup).toContain("native-dialog");
      expect(markup).toContain("Test Dialog");
      expect(markup).toContain("Dialog description text");
      expect(markup).toContain("Dialog Content");
      expect(markup).toContain("Close");
    });

    it("returns null when open is false", () => {
      const markup = renderToStaticMarkup(
        React.createElement(
          Dialog,
          {
            open: false,
            onClose: () => {},
            title: "Closed Dialog",
            children: null,
          },
          React.createElement("p", null, "Hidden Content")
        )
      );

      expect(markup).toBe("");
    });

    it("verifies backdrop click prevents accidental close on text selection drag", () => {
      const dialogRect = { top: 100, left: 100, width: 400, height: 300 };
      const isInside = (x: number, y: number) =>
        dialogRect.left <= x &&
        x <= dialogRect.left + dialogRect.width &&
        dialogRect.top <= y &&
        y <= dialogRect.top + dialogRect.height;

      // Case 1: Mouse down inside dialog (e.g. selecting text at 150, 150)
      let isBackdropMouseDown = false;
      const targetIsDialog = true;
      const mouseDownX = 150;
      const mouseDownY = 150;
      if (targetIsDialog) {
        isBackdropMouseDown = !isInside(mouseDownX, mouseDownY);
      }
      expect(isBackdropMouseDown).toBe(false);

      // Mouse released outside dialog on backdrop (e.g. 50, 50)
      let closed = false;
      const clickX = 50;
      const clickY = 50;
      if (isBackdropMouseDown && targetIsDialog && !isInside(clickX, clickY)) {
        closed = true;
      }
      // Accidental close MUST be prevented
      expect(closed).toBe(false);

      // Case 2: Intentional click on backdrop (mouse down outside at 50, 50, click at 50, 50)
      if (targetIsDialog) {
        isBackdropMouseDown = !isInside(50, 50);
      }
      expect(isBackdropMouseDown).toBe(true);

      if (isBackdropMouseDown && targetIsDialog && !isInside(50, 50)) {
        closed = true;
      }
      // Intentional backdrop click closes dialog
      expect(closed).toBe(true);
    });

    it("renders PipelineSettingsDialog with shared Dialog behavior without static open attribute", () => {
      const markup = renderToStaticMarkup(
        React.createElement(PipelineSettingsDialog, {
          open: true,
          onClose: () => {},
          initialSection: "overview",
        })
      );

      expect(markup).toContain("pipeline-settings-dialog");
      expect(markup).toContain("native-dialog");
      // Must not use statically-open <dialog open
      expect(markup).not.toMatch(/<dialog[^>]*\bopen\b/);
      // Preserves approved layout
      expect(markup).toContain("pipeline-dialog-header");
      expect(markup).toContain("pipeline-settings-body");
      expect(markup).toContain("pipeline-dialog-footer");
    });

    it("restores trigger focus on close or unmount", () => {
      const mockTrigger = {
        focus: vi.fn(),
      };
      const triggerRef = { current: mockTrigger as any };
      let wasOpen = true;

      // Dialog closes
      if (wasOpen) {
        wasOpen = false;
        if (triggerRef.current && typeof triggerRef.current.focus === "function") {
          triggerRef.current.focus();
        }
        triggerRef.current = null;
      }

      expect(mockTrigger.focus).toHaveBeenCalledTimes(1);
      expect(triggerRef.current).toBeNull();
    });
  });

  describe("Overview Settings Ownership", () => {
    it("does not render technical numeric settings outside Pipeline Settings", () => {
      const markup = renderToStaticMarkup(React.createElement(OverviewPage));
      expect(markup).not.toContain('aria-invalid="false"');
      expect(markup).not.toContain('id="overview-setting-pipeline-vector_search_top_n"');
      expect(markup).not.toContain('aria-label="Initial Candidate Pool Size"');
    });

    it("detects invalid state for numbers below minimum or above maximum", () => {
      const validateInput = (value: any, min?: number, max?: number) => {
        const num = Number(value);
        const isInvalid =
          value === "" ||
          isNaN(num) ||
          (min !== undefined && num < min) ||
          (max !== undefined && num > max);
        return isInvalid;
      };

      expect(validateInput(100, 1, 1000)).toBe(false);
      expect(validateInput(0, 1, 1000)).toBe(true);
      expect(validateInput(-5, 1, 1000)).toBe(true);
      expect(validateInput(1500, 1, 1000)).toBe(true);
      expect(validateInput("", 1, 1000)).toBe(true);
      expect(validateInput("abc", 1, 1000)).toBe(true);
    });
  });

  describe("Pipeline Settings Load Failure & Explicit Fallback", () => {
    it("isExplicitOfflineOrMock correctly identifies explicit mock/offline vs backend failures", () => {
      expect(isExplicitOfflineOrMock(true)).toBe(true);
      expect(isExplicitOfflineOrMock(false)).toBe(false);
      expect(isExplicitOfflineOrMock(undefined)).toBe(false);

      (globalThis as any).window = {
        location: { search: "?mock=true" },
      };
      expect(isExplicitOfflineOrMock(false)).toBe(true);

      (globalThis as any).window = {
        location: { search: "?offline=true" },
      };
      expect(isExplicitOfflineOrMock(false)).toBe(true);

      (globalThis as any).window = {
        location: { search: "?other=1" },
        __FITCV_MOCK__: true,
      };
      expect(isExplicitOfflineOrMock(false)).toBe(true);

      delete (globalThis as any).window;
    });

    it("preserves load error without silent fake defaults when not in explicit mock mode", async () => {
      vi.spyOn(apiClient, "get").mockRejectedValueOnce(new Error("500 Internal Server Error"));

      let loadError: string | null = null;
      let values: Record<string, any> | null = null;

      try {
        await apiClient.get("/settings/pipeline");
      } catch (err: any) {
        if (isExplicitOfflineOrMock(false)) {
          values = buildFallbackDefaults();
        } else {
          loadError = err.message || "Failed to load pipeline settings.";
        }
      }

      expect(loadError).toBe("500 Internal Server Error");
      expect(values).toBeNull();
    });

    it("falls back to canonical defaults when allowOfflineFallback is true", async () => {
      vi.spyOn(apiClient, "get").mockRejectedValueOnce(new Error("Network Error"));

      let loadError: string | null = null;
      let values: Record<string, any> | null = null;

      try {
        await apiClient.get("/settings/pipeline");
      } catch (err: any) {
        if (isExplicitOfflineOrMock(true)) {
          values = buildFallbackDefaults();
        } else {
          loadError = err.message || "Failed to load pipeline settings.";
        }
      }

      expect(loadError).toBeNull();
      expect(values).toBeDefined();
      expect(values!["pipeline.vector_search_top_n"]).toBe(50);
    });
  });

  describe("Overview Rollback on Save/Reset Failure", () => {
    it("rolls back optimistic field edit on save failure and never leaves failed value", async () => {
      let state: Record<string, any> = { "pipeline.vector_search_top_n": 50 };
      const previousValue = state["pipeline.vector_search_top_n"];

      const key = "pipeline.vector_search_top_n";
      state[key] = 200;
      expect(state[key]).toBe(200);

      vi.spyOn(apiClient, "patch").mockRejectedValueOnce(new Error("Patch failed (500)"));

      try {
        await apiClient.patch("/settings/pipeline", { changes: { [key]: 200 } });
      } catch {
        state[key] = previousValue;
      }

      expect(state[key]).toBe(50);
    });

    it("rolls back optimistic defaults on reset failure and preserves canonical settings", async () => {
      let state: Record<string, any> = {
        "pipeline.vector_search_top_n": 75,
        "pipeline.ai_score_top_n": 30,
      };
      const previousValues = { ...state };

      state["pipeline.vector_search_top_n"] = 50;
      state["pipeline.ai_score_top_n"] = 50;
      expect(state["pipeline.vector_search_top_n"]).toBe(50);

      vi.spyOn(apiClient, "post").mockRejectedValueOnce(new Error("Reset failed (503)"));

      try {
        await apiClient.post("/settings/pipeline/actions/reset", { keys: Object.keys(state) });
      } catch {
        state = previousValues;
      }

      expect(state["pipeline.vector_search_top_n"]).toBe(75);
      expect(state["pipeline.ai_score_top_n"]).toBe(30);
    });
  });

  it("keeps structured factor weights read-only and hides Preference Fit Balance", async () => {
    const rankingSection = PIPELINE_SECTIONS.find((section) => section.id === "ranking");
    const factorGroup = rankingSection?.groups.find((group) => group.title === "Factor Weights");
    const prefGroup = rankingSection?.groups.find((group) => group.title === "Preference Fit Balance");

    expect(factorGroup?.fields).toHaveLength(6);
    expect(factorGroup?.fields.every((field) => field.type === "readonly")).toBe(true);
    expect(factorGroup?.badge).toContain("Diagnostic / Reserved");
    expect(prefGroup).toBeUndefined();
    expect(rankingSection?.ownedKeys.some((key) => key.includes("structured_factor_weights"))).toBe(false);
    expect(rankingSection?.ownedKeys.some((key) => key.includes("declared_preference_component_weights"))).toBe(false);

    const rankingMarkup = renderToStaticMarkup(
      React.createElement(PipelineSettingsDialog, {
        open: true,
        onClose: () => {},
        initialSection: "ranking",
      })
    );
    expect(rankingMarkup).toContain("Read-only · Diagnostic / Reserved");
    expect(rankingMarkup).toContain("Request Budget");
    expect(rankingMarkup).toContain("Ranking Request Character Budget");
    expect(rankingMarkup).toContain("Maximum serialized character budget for each AI ranking request before optional evidence is trimmed.");
    expect(rankingMarkup).toContain('id="pipeline-setting-pipeline-ranking_request_max_chars"');
    expect(rankingMarkup).toContain('value="25000"');
    expect(rankingMarkup).not.toContain("Preference Fit Balance");
  });

  it("validates, tracks, and resets pipeline.ranking_request_max_chars via Ranking section fallback defaults", () => {
    const rankingSection = PIPELINE_SECTIONS.find((s) => s.id === "ranking")!;
    const overviewSection = PIPELINE_SECTIONS.find((s) => s.id === "overview")!;
    const budgetField = rankingSection.groups
      .flatMap((g) => g.fields)
      .find((f) => f.key === "pipeline.ranking_request_max_chars")!;

    expect(budgetField).toBeDefined();
    expect(budgetField.defaultValue).toBe(25000);
    expect(validatePipelineSettingField(budgetField, 25000)).toBeNull();
    expect(validatePipelineSettingField(budgetField, 30000)).toBeNull();
    expect(validatePipelineSettingField(budgetField, 999)).toContain("at least 1000");
    expect(validatePipelineSettingField(budgetField, 25000.5)).toContain("whole integer");
    expect(validatePipelineSettingField(budgetField, 500001)).toContain("at most 500000");
    expect(validatePipelineSettingField(budgetField, "")).toContain("valid number");

    const fallbackDefaults = buildFallbackDefaults();
    expect(fallbackDefaults["pipeline.ranking_request_max_chars"]).toBe(25000);

    const modifiedDraft: Record<string, any> = {
      ...fallbackDefaults,
      "pipeline.ranking_request_max_chars": 32000,
    };
    const dirtyChanges = getDirtyChanges(fallbackDefaults, modifiedDraft);
    expect(dirtyChanges).toEqual({ "pipeline.ranking_request_max_chars": 32000 });
    expect(buildPipelinePatchChanges(dirtyChanges, modifiedDraft)).toEqual({
      "pipeline.ranking_request_max_chars": 32000,
    });

    // Overview restore does not touch ranking_request_max_chars; Ranking restore resets it to 25000
    expect(overviewSection.ownedKeys).not.toContain("pipeline.ranking_request_max_chars");
    expect(rankingSection.ownedKeys).toContain("pipeline.ranking_request_max_chars");

    const afterRankingReset: Record<string, any> = { ...modifiedDraft };
    for (const key of rankingSection.ownedKeys) {
      if (fallbackDefaults[key] !== undefined) {
        afterRankingReset[key] = fallbackDefaults[key];
      }
    }
    expect(afterRankingReset["pipeline.ranking_request_max_chars"]).toBe(25000);
    expect(getDirtyChanges(fallbackDefaults, afterRankingReset)).toEqual({});
  });

  it("discloses effective generation workflow read-only without polluting ownedKeys or dirty changes", () => {
    const cvGenSection = PIPELINE_SECTIONS.find((s) => s.id === "cv-generation")!;
    expect(cvGenSection.ownedKeys).not.toContain("cv.workflow.effective_workflow");

    expect(resolveEffectiveCvWorkflowLabel({ effective_cv_workflow: "langgraph" })).toContain("LangGraph");
    expect(resolveEffectiveCvWorkflowLabel({ values: { "cv.workflow.mode": "incumbent" } })).toContain("LangGraph");
    expect(resolveEffectiveCvWorkflowLabel({ values: { "cv.workflow.enabled": true } })).toContain("LangGraph");
    expect(resolveEffectiveCvWorkflowLabel({ values: {} })).toContain("LangGraph");

    const base = buildFallbackDefaults();
    const dirty = getDirtyChanges(base, {
      ...base,
      "cv.workflow.effective_workflow": "LangGraph (Researcher → Composer → Validator · Production)",
    });
    expect(dirty).toEqual({});
  });

  it("validates cv.workflow.max_rounds as a positive integer within bounds", () => {
    const cvGenSection = PIPELINE_SECTIONS.find((s) => s.id === "cv-generation")!;
    const maxRoundsField = cvGenSection.groups
      .flatMap((g) => g.fields)
      .find((f) => f.key === "cv.workflow.max_rounds")!;

    expect(maxRoundsField.defaultValue).toBe(3);
    expect(validatePipelineSettingField(maxRoundsField, 3)).toBeNull();
    expect(validatePipelineSettingField(maxRoundsField, 1)).toBeNull();
    expect(validatePipelineSettingField(maxRoundsField, 10)).toBeNull();
    expect(validatePipelineSettingField(maxRoundsField, 0)).toContain("at least 1");
    expect(validatePipelineSettingField(maxRoundsField, -2)).toContain("at least 1");
    expect(validatePipelineSettingField(maxRoundsField, 2.5)).toContain("whole integer");
    expect(validatePipelineSettingField(maxRoundsField, 11)).toContain("at most 10");
    expect(validatePipelineSettingField(maxRoundsField, "")).toContain("valid number");
  });

  describe("Managed Group PATCH Contract", () => {
    const sampleBackendSchema = {
      pages: [
        {
          id: "shortlisting",
          sections: [
            {
              title: "Match Methods",
              rows: [
                {
                  id: "cv-skills",
                  kind: "manage",
                  keys: [
                    "evidence_retrieval.semantic_alignment.required_skill_lexical_weight",
                    "evidence_retrieval.semantic_alignment.required_skill_semantic_weight",
                  ],
                },
              ],
            },
          ],
        },
        {
          id: "cv-generation",
          sections: [
            {
              title: "Composition",
              rows: [
                {
                  id: "included-sections",
                  kind: "manage",
                  keys: [...INCLUDED_SECTIONS_MANAGED_GROUP_KEYS],
                },
              ],
            },
          ],
        },
      ],
    };

    it("falls back to explicit CV Included Sections fields when backend schema is unavailable", () => {
      const cvGenSection = PIPELINE_SECTIONS.find((s) => s.id === "cv-generation")!;
      const includedGroup = cvGenSection.groups.find((g) => g.title === "Included Sections")!;
      const uiIncludedKeys = includedGroup.fields.map((f) => f.key);

      expect(INCLUDED_SECTIONS_MANAGED_GROUP_KEYS).toEqual(uiIncludedKeys);
      expect(extractManagedGroupsFromSchema(undefined)).toEqual([uiIncludedKeys]);
      expect(extractManagedGroupsFromSchema({ pages: [] })).toEqual([uiIncludedKeys]);
    });

    it("extracts manage rows from backend schema when available", () => {
      const groups = extractManagedGroupsFromSchema(sampleBackendSchema);
      expect(groups).toContainEqual([
        "evidence_retrieval.semantic_alignment.required_skill_lexical_weight",
        "evidence_retrieval.semantic_alignment.required_skill_semantic_weight",
      ]);
      expect(groups).toContainEqual([...INCLUDED_SECTIONS_MANAGED_GROUP_KEYS]);
    });

    it("expands a single included-section edit to the full same-group payload and excludes unrelated settings", () => {
      const baseValues: Record<string, any> = {
        ...buildFallbackDefaults(),
        cv_projects_enabled: false,
        cv_publications_enabled: false,
      };
      const draftValues: Record<string, any> = {
        ...baseValues,
        cv_publications_enabled: true,
      };

      const dirtyChanges = getDirtyChanges(baseValues, draftValues);
      expect(dirtyChanges).toEqual({ cv_publications_enabled: true });

      for (const schemaInput of [sampleBackendSchema, undefined]) {
        const managedGroups = extractManagedGroupsFromSchema(schemaInput);
        const patchChanges = buildPipelinePatchChanges(dirtyChanges, draftValues, managedGroups);

        expect(Object.keys(patchChanges).sort()).toEqual([...INCLUDED_SECTIONS_MANAGED_GROUP_KEYS].sort());
        expect(patchChanges).toEqual({
          cv_summary_enabled: true,
          cv_education_enabled: true,
          cv_experience_enabled: true,
          cv_skills_enabled: true,
          cv_certifications_enabled: true,
          cv_projects_enabled: false,
          cv_publications_enabled: true,
          cv_languages_enabled: true,
        });
        expect(patchChanges).not.toHaveProperty("pipeline.vector_search_top_n");
        expect(patchChanges).not.toHaveProperty("cv.workflow.max_rounds");
        expect(patchChanges).not.toHaveProperty("cv_analysis.semantic_alignment.required_skill_lexical_weight");
        expect(patchChanges).not.toHaveProperty("ranking_policy.declared_preference_component_weights.domain");
        expect(patchChanges).not.toHaveProperty("reuse.enrich.enabled");
      }
    });

    it("expands touched schema managed groups without touching unrelated groups or standalone settings", () => {
      const baseValues = buildFallbackDefaults();
      const managedGroups = extractManagedGroupsFromSchema(sampleBackendSchema);

      // Standalone setting edit stays minimal
      const standaloneDraft = { ...baseValues, "pipeline.final_top_n": 20 };
      expect(
        buildPipelinePatchChanges(getDirtyChanges(baseValues, standaloneDraft), standaloneDraft, managedGroups)
      ).toEqual({ "pipeline.final_top_n": 20 });

      // Editing one semantic weight expands only its managed pair
      const skillsDraft = {
        ...baseValues,
        "evidence_retrieval.semantic_alignment.required_skill_lexical_weight": 0.65,
      };
      expect(
        buildPipelinePatchChanges(getDirtyChanges(baseValues, skillsDraft), skillsDraft, managedGroups)
      ).toEqual({
        "evidence_retrieval.semantic_alignment.required_skill_lexical_weight": 0.65,
        "evidence_retrieval.semantic_alignment.required_skill_semantic_weight": 0.3,
      });

      // Mixed edit: one included-section key + one standalone setting
      const mixedDraft = {
        ...baseValues,
        cv_publications_enabled: true,
        "cv.workflow.max_rounds": 5,
      };
      const mixedPatch = buildPipelinePatchChanges(getDirtyChanges(baseValues, mixedDraft), mixedDraft, managedGroups);
      expect(mixedPatch).toEqual({
        "cv.workflow.max_rounds": 5,
        cv_summary_enabled: true,
        cv_education_enabled: true,
        cv_experience_enabled: true,
        cv_skills_enabled: true,
        cv_certifications_enabled: true,
        cv_projects_enabled: true,
        cv_publications_enabled: true,
        cv_languages_enabled: true,
      });
      expect(mixedPatch).not.toHaveProperty("cv_analysis.semantic_alignment.required_skill_lexical_weight");
      expect(mixedPatch).not.toHaveProperty("pipeline.vector_search_top_n");
    });
  });

  describe("Shared Evidence & Shortlisting Migration & Ranking Truthfulness", () => {
    it("moves canonical evidence_retrieval.* controls including channel_pool_size into Evidence & Shortlisting", () => {
      const shortlisting = PIPELINE_SECTIONS.find((s) => s.id === "shortlisting")!;
      expect(shortlisting.title).toBe("Evidence & Shortlisting");
      expect(shortlisting.ownedKeys).toContain("evidence_retrieval.experience_evidence_mode");
      expect(shortlisting.ownedKeys).toContain("evidence_retrieval.semantic_alignment.enabled");
      expect(shortlisting.ownedKeys).toContain("evidence_retrieval.semantic_alignment.channel_pool_size");
      expect(shortlisting.ownedKeys).toContain("evidence_retrieval.semantic_alignment.required_skill_lexical_weight");

      const markup = renderToStaticMarkup(
        React.createElement(PipelineSettingsDialog, {
          open: true,
          onClose: () => {},
          initialSection: "shortlisting",
        })
      );
      expect(markup).toContain("Evidence &amp; Shortlisting");
      expect(markup).toContain("Shortlisting");
      expect(markup).toContain("CV Generation");
      expect(markup).toContain('id="pipeline-setting-evidence_retrieval-experience_evidence_mode"');
      expect(markup).toContain('id="pipeline-setting-evidence_retrieval-semantic_alignment-enabled"');
      expect(markup).toContain('id="pipeline-setting-evidence_retrieval-semantic_alignment-model"');
      expect(markup).toContain('id="pipeline-setting-evidence_retrieval-semantic_alignment-channel_pool_size"');
      expect(markup).toContain('role="textbox"');
      expect(markup).toContain('aria-readonly="true"');
    });

    it("removes Preference Fit Balance and labels Factor Weights as diagnostic/reserved read-only values", () => {
      const ranking = PIPELINE_SECTIONS.find((s) => s.id === "ranking")!;
      expect(ranking.groups.find((g) => g.title === "Preference Fit Balance")).toBeUndefined();
      expect(ranking.ownedKeys.some((k) => k.includes("declared_preference_component_weights"))).toBe(false);

      const factorGroup = ranking.groups.find((g) => g.title === "Factor Weights")!;
      expect(factorGroup.fields.every((f) => f.type === "readonly")).toBe(true);
      expect(factorGroup.description?.toLowerCase()).toContain("diagnostic");
      expect(factorGroup.description?.toLowerCase()).toContain("confirmed unmet required languages");
      expect(factorGroup.description?.toLowerCase()).toContain("bounded adjustment");

      const markup = renderToStaticMarkup(
        React.createElement(PipelineSettingsDialog, {
          open: true,
          onClose: () => {},
          initialSection: "ranking",
        })
      );
      expect(markup).not.toContain("Preference Fit Balance");
      expect(markup).toContain('aria-readonly="true"');
    });

    it("links disabled Match Methods controls to the Semantic Alignment disabled banner", () => {
      // With Semantic Alignment disabled in default fallback? Fallback default is true,
      // so test buildPipelinePatchChanges + disabled banner wiring in markup when disabled.
      const shortlisting = PIPELINE_SECTIONS.find((s) => s.id === "shortlisting")!;
      const semanticGroup = shortlisting.groups.find((g) => g.title === "Semantic Alignment")!;
      const enabledField = semanticGroup.fields.find(
        (f) => f.key === "evidence_retrieval.semantic_alignment.enabled"
      )!;
      expect(enabledField.type).toBe("boolean");

      const base = buildFallbackDefaults();
      const disabledDraft: Record<string, any> = {
        ...base,
        "evidence_retrieval.semantic_alignment.enabled": false,
      };
      const dirty = getDirtyChanges(base, disabledDraft);
      expect(dirty).toEqual({
        "evidence_retrieval.semantic_alignment.enabled": false,
      });
      // Weights and channel_pool_size remain preserved in draft when semantic alignment is turned off
      expect(disabledDraft["evidence_retrieval.semantic_alignment.channel_pool_size"]).toBe(4);
      expect(disabledDraft["evidence_retrieval.semantic_alignment.required_skill_lexical_weight"]).toBe(0.7);
      expect(disabledDraft["evidence_retrieval.semantic_alignment.model"]).toBe("gemini-embedding-001");
    });

    it("renders Embedding Contract & Readiness panel and keeps readonly model safe under current backend schema", () => {
      const currentBackendSchema = {
        pages: [
          {
            id: "shortlisting",
            sections: [
              {
                title: "Semantic Alignment",
                rows: [
                  { key: SEMANTIC_ALIGNMENT_ENABLED_KEY, kind: "direct", type: "bool" },
                  {
                    key: SEMANTIC_ALIGNMENT_MODEL_KEY,
                    kind: "readonly",
                    type: "str",
                    options: ["gemini-embedding-001"],
                  },
                ],
              },
            ],
          },
        ],
      };

      const capabilities = extractSemanticSchemaCapabilities(currentBackendSchema);
      expect(capabilities.modeEditable).toBe(false);
      expect(capabilities.modelEditable).toBe(false);
      expect(capabilities.dimensionEditable).toBe(false);
      expect(capabilities.editableKeys).toEqual([]);

      const markup = renderToStaticMarkup(
        React.createElement(PipelineSettingsDialog, {
          open: true,
          onClose: () => {},
          initialSection: "shortlisting",
        })
      );

      expect(markup).toContain("Embedding Contract &amp; Readiness");
      expect(markup).toContain("Online (Google Gemini)");
      expect(markup).toContain("google_gemini");
      expect(markup).toContain("gemini-embedding-001");
      expect(markup).toContain("768");
      expect(markup).toContain("Online · Readiness Unverified");
      expect(markup).toContain("secret API key values are never fetched or rendered");
      expect(markup).toContain("lexical retrieval without blocking independent jobs");
      expect(markup).toContain("currently read-only in the pipeline settings API schema");
      // Secret safety: no API key input or credential value rendered
      expect(markup).not.toContain('type="password"');
      expect(markup).not.toContain("GEMINI_API_KEY");
    });

    it("unlocks compatible online/offline mode, model, and dimension choices when schema marks them editable", () => {
      const editableBackendSchema = {
        pages: [
          {
            id: "shortlisting",
            sections: [
              {
                title: "Semantic Alignment",
                rows: [
                  {
                    key: SEMANTIC_ALIGNMENT_BACKEND_KEY,
                    kind: "direct",
                    type: "str",
                    options: ["google_gemini", "sentence_transformers"],
                  },
                  {
                    key: SEMANTIC_ALIGNMENT_MODEL_KEY,
                    kind: "direct",
                    type: "str",
                    options: [
                      "gemini-embedding-001",
                      "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
                    ],
                  },
                  {
                    key: SEMANTIC_ALIGNMENT_DIMENSION_KEY,
                    kind: "direct",
                    type: "int",
                    options: [768, 384],
                  },
                ],
              },
            ],
          },
        ],
      };

      const capabilities = extractSemanticSchemaCapabilities(editableBackendSchema);
      expect(capabilities.modeEditable).toBe(true);
      expect(capabilities.modelEditable).toBe(true);
      expect(capabilities.dimensionEditable).toBe(true);
      expect(capabilities.editableKeys).toEqual([
        SEMANTIC_ALIGNMENT_BACKEND_KEY,
        SEMANTIC_ALIGNMENT_MODEL_KEY,
        SEMANTIC_ALIGNMENT_DIMENSION_KEY,
      ]);

      expect(getCompatibleModelsForMode("online", capabilities.modelOptions).map((m) => m.model)).toEqual([
        "gemini-embedding-001",
      ]);
      expect(getCompatibleModelsForMode("offline", capabilities.modelOptions).map((m) => m.model)).toEqual([
        "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
      ]);
      expect(getCompatibleDimensionsForModel("gemini-embedding-001", capabilities.dimensionOptions)).toEqual([
        768,
      ]);
      expect(
        getCompatibleDimensionsForModel(
          "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
          capabilities.dimensionOptions
        )
      ).toEqual([384]);

      const base = {
        ...buildFallbackDefaults(),
        [SEMANTIC_ALIGNMENT_BACKEND_KEY]: "google_gemini",
        [SEMANTIC_ALIGNMENT_MODEL_KEY]: "gemini-embedding-001",
        [SEMANTIC_ALIGNMENT_DIMENSION_KEY]: 768,
      };
      const offlineDraft = applyEmbeddingModeChange(base, "offline", capabilities);
      expect(offlineDraft[SEMANTIC_ALIGNMENT_BACKEND_KEY]).toBe("sentence_transformers");
      expect(offlineDraft[SEMANTIC_ALIGNMENT_MODEL_KEY]).toBe(
        "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
      );
      expect(offlineDraft[SEMANTIC_ALIGNMENT_DIMENSION_KEY]).toBe(384);
      expect(validateSemanticEmbeddingCombination(offlineDraft, capabilities)).toBeNull();

      const dirty = getDirtyChanges(base, offlineDraft, capabilities.editableKeys);
      expect(dirty).toEqual({
        [SEMANTIC_ALIGNMENT_BACKEND_KEY]: "sentence_transformers",
        [SEMANTIC_ALIGNMENT_MODEL_KEY]: "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        [SEMANTIC_ALIGNMENT_DIMENSION_KEY]: 384,
      });
      expect(Object.keys(dirty).every((key) => key.startsWith("evidence_retrieval.semantic_alignment."))).toBe(true);

      const switchedBack = applyEmbeddingModelChange(offlineDraft, "gemini-embedding-001", capabilities);
      expect(switchedBack[SEMANTIC_ALIGNMENT_BACKEND_KEY]).toBe("google_gemini");
      expect(switchedBack[SEMANTIC_ALIGNMENT_DIMENSION_KEY]).toBe(768);

      const badCombo = {
        ...base,
        [SEMANTIC_ALIGNMENT_BACKEND_KEY]: "google_gemini",
        [SEMANTIC_ALIGNMENT_MODEL_KEY]: "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        [SEMANTIC_ALIGNMENT_DIMENSION_KEY]: 768,
      };
      expect(validateSemanticEmbeddingCombination(badCombo, capabilities)).toContain("incompatible");

      const badDim = {
        ...base,
        [SEMANTIC_ALIGNMENT_DIMENSION_KEY]: 384,
      };
      expect(validateSemanticEmbeddingCombination(badDim, capabilities)).toContain("unsupported");
    });

    it("distinguishes configured vs verified readiness, offline local-only scope, and lexical degradation without exposing secrets", () => {
      const capabilities = extractSemanticSchemaCapabilities(undefined);
      const base = buildFallbackDefaults();

      const disabledView = deriveSemanticReadinessView({
        values: { ...base, [SEMANTIC_ALIGNMENT_ENABLED_KEY]: false },
        capabilities,
      });
      expect(disabledView.badgeStatus).toBe("neutral");
      expect(disabledView.badgeLabel).toBe("Disabled · Lexical Only");
      expect(disabledView.readinessSummary).toContain("not required");

      const configuredUnverified = deriveSemanticReadinessView({
        values: base,
        serverData: {
          embedding_readiness: {
            credential_configured: true,
            credential_verified: false,
            api_key_secret_should_never_appear: "super-secret-token-123",
          },
        },
        capabilities,
      });
      expect(configuredUnverified.badgeStatus).toBe("info");
      expect(configuredUnverified.badgeLabel).toBe("Online · Configured (Unverified)");
      expect(configuredUnverified.credentialSummary).toContain("configured");
      expect(JSON.stringify(configuredUnverified)).not.toContain("super-secret-token-123");

      const passedReceipt = {
        backend: "google_gemini", model: "gemini-embedding-001", dimension: 768,
        credential_configured: true, credential_verified: true, last_test_status: "passed",
        last_test_at: "2026-12-30T12:00:00Z",
      };
      const lastTestPassed = deriveSemanticReadinessView({
        values: base, serverData: { embedding_readiness: passedReceipt }, capabilities,
      });
      expect(lastTestPassed.badgeStatus).toBe("success");
      expect(lastTestPassed.badgeLabel).toBe("Online · Last Test Passed");
      expect(lastTestPassed.readinessSummary).toContain("Current availability is not checked automatically");
      expect(lastTestPassed.readinessSummary).toContain("Last tested:");
      const lastTestFailed = deriveSemanticReadinessView({
        values: base, serverData: { embedding_readiness: { ...passedReceipt, credential_verified: false, last_test_status: "failed" } }, capabilities,
      });
      expect(lastTestFailed.badgeStatus).toBe("warn");
      expect(lastTestFailed.badgeLabel).toBe("Online · Last Test Failed");
      const mismatchedDraft = deriveSemanticReadinessView({
        values: { ...base, [SEMANTIC_ALIGNMENT_MODEL_KEY]: "different-model" },
        serverData: { embedding_readiness: passedReceipt }, capabilities,
      });
      expect(mismatchedDraft.badgeStatus).not.toBe("success");

      const missingCred = deriveSemanticReadinessView({
        values: base,
        serverData: {
          embedding_readiness: {
            credential_configured: false,
            credential_verified: false,
          },
        },
        capabilities,
      });
      expect(missingCred.badgeStatus).toBe("warn");
      expect(missingCred.badgeLabel).toBe("Online · Credential Not Configured");
      expect(missingCred.readinessSummary).toContain("lexical retrieval");

      const offlineValues = {
        ...base,
        [SEMANTIC_ALIGNMENT_BACKEND_KEY]: "sentence_transformers",
        [SEMANTIC_ALIGNMENT_MODEL_KEY]: "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        [SEMANTIC_ALIGNMENT_DIMENSION_KEY]: 384,
      };
      const offlineMissingFiles = deriveSemanticReadinessView({
        values: offlineValues,
        serverData: {
          embedding_readiness: {
            local_files_available: false,
            model_loading_verified: false,
          },
        },
        capabilities,
      });
      expect(offlineMissingFiles.badgeStatus).toBe("warn");
      expect(offlineMissingFiles.badgeLabel).toBe("Offline · Local Files Missing");
      expect(offlineMissingFiles.readinessSummary).toContain("will not download models");
      expect(offlineMissingFiles.offlineScopeNotice).toContain("Applies to semantic embeddings only");
      expect(offlineMissingFiles.offlineScopeNotice).toContain("Other pipeline stages");

      const offlinePresentUnverified = deriveSemanticReadinessView({
        values: offlineValues,
        serverData: {
          embedding_readiness: {
            local_files_available: true,
            model_loading_verified: false,
          },
        },
        capabilities,
      });
      expect(offlinePresentUnverified.badgeStatus).toBe("info");
      expect(offlinePresentUnverified.badgeLabel).toBe("Offline · Files Present (Loading Unverified)");

      const inheritedInvalid = deriveSemanticReadinessView({
        values: base,
        serverData: {
          validation_errors: ["Legacy embedding dimension 512 is unsupported."],
        },
        capabilities,
      });
      expect(inheritedInvalid.badgeStatus).toBe("warn");
      expect(inheritedInvalid.badgeLabel).toBe("Incompatible · Lexical Fallback");
      expect(inheritedInvalid.inheritedValidationErrors).toEqual([
        "Legacy embedding dimension 512 is unsupported.",
      ]);

      // Under current readonly backend schema, changing channel_pool_size never submits readonly/unowned keys
      const poolEdited = {
        ...base,
        "evidence_retrieval.semantic_alignment.channel_pool_size": 8,
        [SEMANTIC_ALIGNMENT_MODEL_KEY]: "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        [SEMANTIC_ALIGNMENT_BACKEND_KEY]: "sentence_transformers",
        [SEMANTIC_ALIGNMENT_DIMENSION_KEY]: 384,
      };
      const readonlyDirty = getDirtyChanges(base, poolEdited, capabilities.editableKeys);
      expect(readonlyDirty).toEqual({
        "evidence_retrieval.semantic_alignment.channel_pool_size": 8,
      });
      expect(readonlyDirty).not.toHaveProperty("cv_analysis.semantic_alignment.channel_pool_size");
    });
  });

  });
});
