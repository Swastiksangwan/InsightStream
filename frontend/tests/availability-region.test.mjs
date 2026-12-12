import assert from "node:assert/strict";
import test from "node:test";
import { availabilityDiscoverHref, contentRegionHref, normalizeRegion } from "../lib/availability-region.ts";

test("US fallback navigation preserves the displayed region and offer category", () => {
  const href = availabilityDiscoverHref({ name: "Synthetic Stream", availability_type: "rent", region_code: "US" });
  const params = new URL(href, "https://example.test").searchParams;
  assert.equal(params.get("region"), "US");
  assert.equal(params.get("availability_type"), "rent");
  assert.equal(params.get("platform"), "Synthetic Stream");
});

test("discovery detail links preserve selected region without changing ordinary cards", () => {
  assert.equal(contentRegionHref(84, "US"), "/content/84?region=US");
  assert.equal(contentRegionHref(84), "/content/84");
});

test("free and ad-supported navigation retains monetization and normalized country", () => {
  for (const type of ["free", "ads", "streaming", "buy"]) {
    const params = new URL(availabilityDiscoverHref({ name: "X", availability_type: type, region_code: "in" }), "https://example.test").searchParams;
    assert.equal(params.get("availability_type"), type);
    assert.equal(params.get("region"), "IN");
  }
  assert.equal(normalizeRegion("bad&region=US"), "IN");
});
