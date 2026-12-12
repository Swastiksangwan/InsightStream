import assert from "node:assert/strict";
import test from "node:test";
import { availabilityAccessText, getAvailabilityDisplay } from "../lib/availability-display.ts";

const platforms = [{ name: "Example Stream", availability_type: "streaming", region_code: "IN", source_name: "tmdb" }];
const context = (overrides = {}) => ({ requested_region: "IN", displayed_region: "IN", is_fallback: false, ...overrides });
const verified = { last_verified_at: "2026-11-09T00:15:00Z", last_status: "success" };

test("historical offers are compactly labelled without claiming verification", () => {
  const display = getAvailabilityDisplay(platforms, context());
  assert.equal(display.country, "India");
  assert.equal(display.freshness, "Historical listing · Not recently verified");
  assert.equal(display.verifiedAt, null);
  assert.equal(availabilityAccessText(platforms, context()), "Streaming listed in India · Historical");
});

test("verified offers display the source collection date in UTC", () => {
  const availability = context({ ...verified, last_verified_at: "2026-11-09T00:15:00+05:30" });
  const display = getAvailabilityDisplay(platforms, availability);
  assert.equal(display.freshness, "Verified Nov 8, 2026");
  assert.equal(display.verifiedAt, availability.last_verified_at);
  assert.equal(availabilityAccessText(platforms, availability), "Streaming listed in India · Verified Nov 8, 2026");
});

test("verified empty and unknown regions remain different states", () => {
  const empty = context({ ...verified, successful_empty: true, last_status: "empty" });
  assert.equal(getAvailabilityDisplay([], empty).emptyMessage, "No offers listed for India at the last verified check.");
  assert.equal(availabilityAccessText([], empty), "No offers listed in India at last check · Verified Nov 9, 2026");
  assert.equal(getAvailabilityDisplay([], context()).emptyMessage, "No availability information for India.");
  assert.equal(getAvailabilityDisplay([], context()).freshness, "Not yet verified");
  assert.equal(availabilityAccessText([], context()), "Availability unknown in India");
});

test("TMDb empty state does not hide another source's actual regional offers", () => {
  const availability = context({ ...verified, successful_empty: true });
  const offers = [{ ...platforms[0], source_name: "another_source" }];
  const display = getAvailabilityDisplay(offers, availability);
  assert.equal(display.hasOffers, true);
  assert.equal(display.verifiedEmpty, false);
  assert.equal(display.freshness, "TMDb verified Nov 9, 2026 · Other listings unverified");
  assert.match(availabilityAccessText(offers, availability), /Includes unverified listings$/);
  assert.match(availabilityAccessText(offers, availability), /^Streaming listed/);
});

test("provider failure preserves last-good offers and collection time", () => {
  const availability = context({ ...verified, last_status: "failed" });
  const before = structuredClone({ platforms, availability });
  const display = getAvailabilityDisplay(platforms, availability);
  assert.equal(display.hasOffers, true);
  assert.equal(display.freshness, "Latest provider check failed · Last verified Nov 9, 2026");
  assert.equal(display.verifiedAt, availability.last_verified_at);
  assert.equal(availabilityAccessText(platforms, availability), "Streaming listed in India · Last check failed");
  assert.deepEqual({ platforms, availability }, before);
});

test("a failed first check cannot imply successful collection or confirmed absence", () => {
  const availability = context({ last_status: "failed" });
  assert.equal(getAvailabilityDisplay([], availability).freshness, "Latest provider check failed · Availability unknown");
  assert.equal(getAvailabilityDisplay([], availability).verifiedEmpty, false);
  assert.equal(getAvailabilityDisplay(platforms, availability).freshness, "Latest provider check failed · Offers unverified");
});

test("failure after a verified empty response preserves the last known empty state", () => {
  const availability = context({ ...verified, successful_empty: true, last_status: "failed" });
  const display = getAvailabilityDisplay([], availability);
  assert.equal(display.verifiedEmpty, true);
  assert.match(display.emptyMessage, /at the last verified check/);
  assert.match(display.freshness, /failed · Last verified Nov 9/);
});

test("fallback identifies displayed and requested countries, including Access", () => {
  const fallback = context({ displayed_region: "US", is_fallback: true });
  const offers = [{ name: "Example Rental", availability_type: "rent", region_code: "US" }];
  const display = getAvailabilityDisplay(offers, fallback);
  assert.equal(display.country, "US");
  assert.equal(display.fallback, "Showing US offers · India requested");
  assert.equal(availabilityAccessText(offers, fallback), "Rent listed in US · Historical · Fallback for India");
});

test("Access uses the actual selected region and monetization rather than generated summary wording", () => {
  const availability = context({ requested_region: "US", displayed_region: "US" });
  for (const [type, label] of [["rent", "Rent"], ["buy", "Buy"], ["free", "Free offers"], ["ads", "Ad-supported offers"]]) {
    assert.equal(availabilityAccessText([{ name: "Example", availability_type: type, region_code: "US" }], availability), `${label} listed in US · Historical`);
  }
});

test("invalid dates and a bare empty flag never claim verified availability", () => {
  const availability = context({ last_verified_at: "invalid", successful_empty: true });
  assert.equal(getAvailabilityDisplay([], availability).verifiedDate, null);
  assert.equal(getAvailabilityDisplay([], availability).verifiedEmpty, false);
  assert.equal(getAvailabilityDisplay([], availability).emptyMessage, "No availability information for India.");
});

test("incomplete checks retain last-good provenance without reporting a provider success", () => {
  const availability = context({ ...verified, last_status: "incomplete" });
  assert.equal(getAvailabilityDisplay(platforms, availability).freshness, "Latest provider check incomplete · Last verified Nov 9, 2026");
  assert.equal(availabilityAccessText(platforms, availability), "Streaming listed in India · Last check incomplete");
});

test("missing context falls back to known regional labels without inventing a country", () => {
  assert.equal(getAvailabilityDisplay(platforms).country, "India");
  assert.equal(getAvailabilityDisplay([]).country, null);
  assert.equal(getAvailabilityDisplay([]).emptyMessage, "No availability information for this region.");
});
