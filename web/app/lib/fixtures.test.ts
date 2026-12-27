// SPDX-License-Identifier: MIT
import { expect, test } from "vitest";
import { z } from "zod";
import api from "../../../docs/contracts/weather.openapi.json";
import analysis from "../fixtures/analysis.json";
import keograms from "../fixtures/keograms.json";
import search from "../fixtures/search.json";
import stills from "../fixtures/stills.json";
import { parseSearchResults, seekLink } from "./search";

// The UI deliberately drops malformed items. Validate the raw fixtures instead,
// moving OpenAPI's local references into JSON Schema's definitions namespace.
const $defs = JSON.parse(JSON.stringify(api.components.schemas).replaceAll("#/components/schemas/", "#/$defs/"));
function contract(name: keyof typeof api.components.schemas) {
  return z.fromJSONSchema({ $defs, $ref: `#/$defs/${name}` }, { defaultTarget: "draft-2020-12" });
}

test("keogram and still pages satisfy the generated response contracts", () => {
  contract("KeogramPage").parse(keograms);
  contract("StillPage").parse(stills);
});

test("each analysis variant satisfies the generated contract", () => {
  const schema = contract("Analysis");
  for (const variant of Object.values(analysis)) schema.parse(variant);
  expect(schema.safeParse({ ...analysis.complete, state: "unknown" }).success).toBe(false);
});

test("search results satisfy the contract and cite only instants within their evidence", () => {
  contract("SearchResults").parse(search);
  const results = parseSearchResults(search)!;
  expect(results.hits).toHaveLength(search.count);
  // SearchHit.cited is a cross-field constraint that OpenAPI cannot express.
  for (const hit of results.hits) if (hit.seek) expect(seekLink(hit)).not.toBeNull();
});
