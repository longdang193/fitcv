# Bundled myCVs renderer

The `myCVs` repository is the canonical renderer source. FitCV keeps an exact runtime copy so installed deployments do not depend on a sibling checkout.

Bundled runtime assets:

- `build_refined_converter_generic.py` - Markdown/HTML/PDF conversion script, synchronized from `myCVs`.
- `long-dang-template.css` - the application CV stylesheet; identical to `myCVs/tmp/pdfs/long-dang-template.css`.
- `fonts/Inter-Regular.ttf` and `fonts/Inter-Bold.ttf` - renderer font inputs.

The converter includes HTML sanitization before Chromium rendering. Keep this behavior covered in both repositories when changing the source. `apply_cv_layout_fix.py` remains a one-off source mutation tool, not a runtime dependency.

## Synchronization

After changing the renderer in `myCVs`, copy the canonical converter and any intentionally shared CSS/font assets here. `config/policy/mycvs_v1_release.json` records the bundled converter and stylesheet SHA-256 values; refresh them after syncing. Do not patch this copy independently; security behavior belongs in the canonical source and its tests.

The converter and stylesheet SHA-256 values are recorded in render proof for reproducibility.

## Local setup

Install the renderer dependencies and browser once and ensure `pandoc` is available:

```text
uv pip install -r scripts/renderers/mycvs_v1/requirements.txt
uv run playwright install chromium
```

When `cv.renderer.strategy` is `mycvs_v1`, FitCV always uses this release-pinned converter; no environment opt-in is required and an invalid/missing release must fail closed instead of falling back to Pandoc. When converter, stylesheet, and font paths are not supplied, FitCV resolves the bundled files from this directory. Explicit converter and stylesheet paths still take precedence only when they match the release manifest. Font paths may be overridden, but the manifest does not pin font files.
