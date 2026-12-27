// SPDX-License-Identifier: MIT
import { expect, test } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { AnalysisPanel } from "./analysis";
import { analysisField, ANALYSIS_LABEL, EDITOR_LABEL, STATION_LABEL } from "../lib/weather-api";
import variants from "../fixtures/analysis.json";

const parse = (value: unknown) => analysisField.parse(value);

test("missing analysis leaves playback available on both video and day pages", () => {
  const unavailable = { ...variants.pending, state: "unavailable" };
  const missing = parse({ ...unavailable, reason: "no_analysis" });
  const media = parse({ ...unavailable, reason: "media_unavailable" });
  for (const compact of [false, true]) {
    const html = renderToStaticMarkup(<AnalysisPanel analysis={missing} compact={compact} />);
    expect(html).toContain("No AI description is available.");
    expect(html).not.toMatch(/Pending|retried|no playable media/);
    expect(renderToStaticMarkup(<AnalysisPanel analysis={media} compact={compact} />)).toContain("no playable media");
  }
});

test("every state carries the AI label, its state and, when complete or degraded, provenance and coverage", () => {
  for (const [state, value] of Object.entries(variants)) {
    const html = renderToStaticMarkup(<AnalysisPanel analysis={parse(value)} />);
    expect(html).toContain(ANALYSIS_LABEL);
    expect(html).toContain(state === "pending" ? "Pending" : state === "failed" ? "Failed" : state === "degraded" ? "Degraded" : "Complete");
    if (state === "complete" || state === "degraded") {
      expect(html).toContain("Model llm.primary.longctx.mm");
      expect(html).toContain("prompt 1f2e3d4c5b6a7980");
      expect(html).toMatch(/Analysis coverage: 88% of the source interval reviewed · 11 of 13 hour windows/);
    } else {
      expect(html).toContain("No AI description is available.");
      expect(html).toContain("retried nightly");
    }
  }
  expect(renderToStaticMarkup(<AnalysisPanel analysis={parse(variants.complete)} />)).toContain("sampled frames and keogram");
  expect(renderToStaticMarkup(<AnalysisPanel analysis={parse(variants.degraded)} />)).toContain("sampled frames only");
});

test("model text is escaped, unknown fields are dropped and a broken analysis degrades alone", () => {
  const hostile = parse({ ...variants.complete, description: "<img src=x onerror=alert(1)>", claims: [{ text: "<script>x</script>", basis: "visual" }, { text: "unknown basis", basis: "inference" }] });
  const html = renderToStaticMarkup(<AnalysisPanel analysis={hostile} />);
  expect(html).not.toContain("<img");
  expect(html).not.toContain("<script>");
  expect(html).toContain("&lt;img src=x onerror=alert(1)&gt;");
  // An unknown basis fails closed: that claim is dropped, the rest stay.
  expect(hostile.claims.map((claim) => claim.text)).toEqual(["<script>x</script>"]);
  expect(html).not.toContain("unknown basis");
  const degraded = parse({ ...variants.degraded, raw_response: "RAW-MODEL-TEXT-SENTINEL" });
  expect("raw_response" in degraded).toBe(false);
  expect(renderToStaticMarkup(<AnalysisPanel analysis={degraded} />)).not.toContain("RAW-MODEL-TEXT-SENTINEL");
  expect(parse({ state: 42 }).state).toBe("unavailable");
  expect(parse({ ...variants.complete, state: "oracle" }).state).toBe("unavailable");
});

test("the compact day-card form shows only the label, state and description", () => {
  const html = renderToStaticMarkup(<AnalysisPanel analysis={parse(variants.complete)} compact />);
  expect(html).toContain(ANALYSIS_LABEL);
  expect(html).not.toContain("Model llm.primary.longctx.mm");
});

test("an editor's revision is labelled as the editor's, never as AI output, and shows no model", () => {
  const edited = parse({ ...variants.complete, author: "editor", label: "Editor-written description" });
  const html = renderToStaticMarkup(<AnalysisPanel analysis={edited} />);
  expect(html).toContain(EDITOR_LABEL);
  expect(html).not.toContain(ANALYSIS_LABEL);
  expect(html).not.toContain("Model llm.primary.longctx.mm");
  // A garbled label cannot relabel an editor's text as AI output, or the reverse.
  expect(renderToStaticMarkup(<AnalysisPanel analysis={parse({ ...variants.complete, author: "editor", label: 7 })} />)).toContain(EDITOR_LABEL);
  expect(parse({ ...variants.complete, author: undefined }).author).toBe("ai");
  // No hour passed visual review: station data only, never the AI label or model provenance.
  const station = renderToStaticMarkup(<AnalysisPanel analysis={parse({ ...variants.degraded, author: "station", label: STATION_LABEL })} />);
  expect(station).toContain(STATION_LABEL);
  expect(station).not.toContain(ANALYSIS_LABEL);
  expect(station).not.toContain("Model llm.primary.longctx.mm");
});
test("public tags are shown as escaped text and an absent or malformed editorial block shows nothing", async () => {
  const { EditorialPanel } = await import("./analysis");
  const { editorialField } = await import("../lib/weather-api");
  const tagged = editorialField.parse({ revision: 2, description: "Edited", human_edited: true, tags: ["<b>snow</b>"] });
  expect(renderToStaticMarkup(<EditorialPanel editorial={tagged} />)).toContain("&lt;b&gt;snow&lt;/b&gt;</li>");
  expect(editorialField.parse(undefined)).toEqual({ revision: 0, description: null, human_edited: false, tags: [] });
  expect(editorialField.parse({ human_edited: "yes" }).human_edited).toBe(false);
  expect(renderToStaticMarkup(<EditorialPanel editorial={editorialField.parse(undefined)} />)).toBe("");
});
