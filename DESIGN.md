---
preset: precision-obsidian
surface: WebSearchCrawl Local Explorer (/ui) and GitHub Visual Assets
themes:
  - dark
  - light
contrast_target: WCAG AA (>= 4.5:1)
---

# WebSearchCrawl Design System (`DESIGN.md`)

## 1. Visual Rationale

WebSearchCrawl is a local systems-engineering workbench for AI web retrieval, adaptive crawling, and deterministic WARC replay. Its local `/ui` explorer and repository visuals follow an instrument-panel aesthetic: crisp hairline borders, tabular numerals for millisecond telemetry, high-contrast neutral ink, and one calm signal accent (`#0ea5e9` / `#0284c7`) paired with semantic emerald status (`#10b981` / `#059669`).

Avoid decorative purple-pink gradients, repeated eyebrow pill spam, or ornamental blur cards. Hierarchy comes from scale, mono telemetry alignment, and generous negative space.

## 2. Color Tokens (CSS Custom Properties)

| Token | Dark (`:root` / `[data-theme="dark"]`) | Light (`[data-theme="light"]`) | Purpose |
| --- | --- | --- | --- |
| `--bg-canvas` | `#09090b` | `#fafafa` | Page background canvas |
| `--bg-surface` | `#111114` | `#ffffff` | Primary panel and table surfaces |
| `--bg-subtle` | `#18181b` | `#f4f4f5` | Hover rows, code wells, secondary bands |
| `--border-hairline` | `#27272a` | `#e4e4e7` | 1px structural dividers |
| `--text-primary` | `#f4f4f5` | `#09090b` | Headings, primary metrics, cell labels |
| `--text-secondary` | `#a1a1aa` | `#52525b` | Descriptions, column headers, units |
| `--accent` | `#38bdf8` | `#0284c7` | Active links, protocol tags, focus rings |
| `--status-ok` | `#34d399` | `#059669` | Healthy daemon, passing gates, live status |
| `--status-warn` | `#fbbf24` | `#b45309` | Degraded or optional sidecar states |

## 3. Typography & Layout Rhythm

- **Sans UI**: `"Inter", "Segoe UI", system-ui, -apple-system, sans-serif`
- **Telemetry / Code**: `"JetBrains Mono", "Cascadia Code", ui-monospace, Consolas, monospace` with `font-variant-numeric: tabular-nums` on every latency, count, and timestamp cell.
- **Spacing scale**: `4px`, `8px`, `12px`, `16px`, `24px`, `32px` grid; max content width `1040px`; single-column responsive collapse below `760px`.
- **Accessibility**: Explicit `<meta name="viewport">`, visible `2px solid var(--accent)` `:focus-visible` outline on all buttons/links, semantic landmarks (`<header>`, `<main>`, `<section>`, `<table>`), and zero middle-dot (`U+00B7`) separators.
