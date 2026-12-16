import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

// Render the actual TSX with the project's React and TypeScript, without a DOM dependency.
const component = readFileSync(new URL("../components/RatingList.tsx", import.meta.url), "utf8");
const compiled = ts.transpileModule(component, {
  fileName: "RatingList.tsx",
  compilerOptions: { jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2021, module: ts.ModuleKind.CommonJS },
});
const exports = {};
new Function("exports", "require", compiled.outputText)(exports, createRequire(import.meta.url));

const native = ["IMDb", "TMDb"].map((display_name) => ({
  source_name: display_name.toLowerCase(), display_name, raw_score: 8, raw_score_scale: 10,
  normalized_score: 80, vote_count: 500, included_in_unified_score: true,
}));
const film = {
  display_name: "Letterboxd", source_name: "letterboxd", raw_score: 4.21, raw_score_scale: 5,
  normalized_score: 84.2, rating_url: "https://letterboxd.com/film/example/", vote_count: 12345,
};

function render(extra, contentType = "movie") {
  const ratings = { sources: extra ? [...native, extra] : native, unified_score: 80, scoring_source_count: 2 };
  return renderToStaticMarkup(createElement(exports.RatingList, { ratings, contentType }));
}

test("movie keeps the original star precision, site count, film link and independent score", () => {
  const html = render(film);
  assert.match(html, /4\.21\/5/);
  assert.match(html, /12,345 ratings/);
  assert.ok(html.includes(film.rating_url));
  assert.match(html, /Audience snapshot/);
  assert.match(html, /IMDb \+ TMDb vote-backed average/);
  assert.equal(html.match(/8\/10 · 500/g).length, 2);
  assert.doesNotMatch(html, /iframe|embed\.letterboxd/);
});

test("no invented count or link when only a historical rating is known", () => {
  for (const vote_count of [undefined, null, 0, -1, 1.2]) {
    const html = render({ ...film, vote_count, rating_url: null, rating_count_label: "999 ratings" });
    assert.match(html, /4\.21\/5/);
    assert.doesNotMatch(html, /\d ratings|Open source page|href=/);
  }
  assert.match(render({ ...film, vote_count: 1 }), /1 rating</);
});

test("series, missing snapshots and invalid stars leave the two other sources intact", () => {
  const baseline = render(null);
  assert.doesNotMatch(baseline, /Letterboxd/);
  assert.equal(render(film, "series"), baseline);
  assert.equal(render({ ...film, raw_score_scale: 10 }), baseline);
  for (const raw_score of [null, 0, 0.1, 5.1, NaN]) {
    assert.equal(render({ ...film, raw_score }), baseline);
  }
});
