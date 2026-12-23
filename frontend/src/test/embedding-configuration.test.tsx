import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import React from "react";
import { discoverFeatureRoutes, matchRoute } from "../app/route-registry";
import { EmbeddingConfigurationPage, embeddingChanges } from "../features/embedding-configuration/route";
import { applyEmbeddingModeChange, SEMANTIC_ALIGNMENT_BACKEND_KEY as BACKEND, SEMANTIC_ALIGNMENT_MODEL_KEY as MODEL, SEMANTIC_ALIGNMENT_DIMENSION_KEY as DIMENSION } from "../features/pipeline-settings/semantic-embedding";

describe("Embedding Configuration", () => {
  it("registers the dedicated page adjacent to LLM configuration", () => {
    const routes = discoverFeatureRoutes();
    const route = matchRoute("#/settings/embedding-configuration", routes);
    expect(route.id).toBe("embedding-configuration");
    expect(route.group).toBe("settings");
    expect(route.order).toBeGreaterThan(routes.find(r => r.id === "llm-configuration")!.order!);
    expect(matchRoute("#/embedding-configuration", routes).id).toBe(route.id);
    expect(renderToStaticMarkup(React.createElement(EmbeddingConfigurationPage))).toContain("Embedding Configuration");
  });
  it("patches only shared embedding settings, atomically switching backend, model and dimension", () => {
    const saved = { [BACKEND]: "google_gemini", [MODEL]: "gemini-embedding-001", [DIMENSION]: 768, "pipeline.ai_score_top_n": 50 };
    const draft = applyEmbeddingModeChange(saved, "offline", { modeEditable: true, modelEditable: true, dimensionEditable: true, editableKeys: [BACKEND, MODEL, DIMENSION] });
    expect(embeddingChanges(saved, {...draft, api_key: "never-in-settings", "pipeline.ai_score_top_n": 100})).toEqual({
      [BACKEND]: "sentence_transformers", [MODEL]: "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2", [DIMENSION]: 384,
    });
  });
});
