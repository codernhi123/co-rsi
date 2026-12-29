// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import assert from "node:assert/strict";
import test from "node:test";
import {
  fmtMetrics,
  fmtNumber,
  fmtTime,
  fmtTimeFull,
  fmtTokens,
  formatMetric,
  metricDefinitionForValue,
  pad2,
  scoreOf,
  shortPath,
  tokenSummary,
} from "../../../corsi/lab/frontend/src/utils/format.js";

test("pad2 pads single-digit values and keeps multi-digit values", () => {
  assert.equal(pad2(0), "00");
  assert.equal(pad2(7), "07");
  assert.equal(pad2(12), "12");
});

test("fmtTime and fmtTimeFull handle empty, invalid, current-year, and prior-year dates", () => {
  assert.equal(fmtTime(null), "-");
  assert.equal(fmtTime("not-a-date"), "-");
  assert.equal(fmtTimeFull(0), "-");
  assert.equal(fmtTimeFull("invalid"), "-");

  const priorDate = new Date(2020, 4, 6, 9, 8, 7);
  assert.equal(fmtTime(priorDate.getTime() / 1000), "2020-05-06 09:08:07");
  assert.equal(fmtTime(priorDate.getTime() / 1000, { short: true }), "2020-05-06 09:08");
  assert.equal(fmtTimeFull(priorDate.getTime() / 1000), "2020-05-06 09:08:07");

  const thisYear = new Date().getFullYear();
  const sameYearDate = new Date(thisYear, 0, 2, 3, 4, 5);
  assert.equal(fmtTime(sameYearDate.toISOString()), "01-02 03:04:05");
  assert.equal(fmtTime(sameYearDate.toISOString(), { short: true }), "01-02 03:04");
  assert.equal(fmtTimeFull(sameYearDate.toISOString()), `${thisYear}-01-02 03:04:05`);
});

test("fmtNumber formats nullish, non-numeric, integers, and decimals", () => {
  assert.equal(fmtNumber(null), "-");
  assert.equal(fmtNumber(undefined), "-");
  assert.equal(fmtNumber("abc"), "abc");
  assert.equal(fmtNumber(42), "42");
  assert.equal(fmtNumber(Math.PI), "3.14");
  assert.equal(fmtNumber(-123.456), "-123.5");
});

test("tokenSummary prefers summary, then reported, display, and known tokens", () => {
  const explicit = { tokens: 10, complete: true };
  assert.equal(tokenSummary({ summary: explicit, reported_tokens: 99 }), explicit);
  assert.deepEqual(tokenSummary({ reported_tokens: 120, reported_complete: 1 }), { tokens: 120, complete: true });
  assert.deepEqual(tokenSummary({ display_tokens: 80, complete: false }), { tokens: 80, complete: false });
  assert.deepEqual(tokenSummary({ known_tokens: 55, complete: false }), { tokens: 55, complete: false });
  assert.deepEqual(tokenSummary({ known_tokens: 0, complete: false }), { tokens: null, complete: false });
  assert.deepEqual(tokenSummary({ known_tokens: 0, complete: true }), { tokens: 0, complete: true });
});

test("formatMetric, metricDefinitionForValue, and fmtMetrics format metric summaries", () => {
  assert.equal(formatMetric(Number.NaN), "—");
  assert.equal(formatMetric(0.756, { format: "percent" }), "75.6%");
  assert.equal(formatMetric(1234.56, { format: "integer", unit: "ms" }), "1,235 ms");
  assert.equal(formatMetric(2.345, { unit: "s" }), "2.35 s");

  assert.deepEqual(metricDefinitionForValue({}, "correct", 0.5), { format: "percent", label: "正确率" });
  assert.deepEqual(metricDefinitionForValue({}, "correct", 1.5), {});
  const custom = { format: "integer", label: "得分" };
  assert.equal(metricDefinitionForValue({ correct: custom }, "correct", 0.5), custom);

  assert.equal(fmtMetrics(null), "-");
  assert.equal(fmtMetrics({ a: null, b: undefined }), "-");
  assert.equal(fmtMetrics({ correct: 0.5, score: 12.345 }), "正确率 50% · score 12.35");
  assert.equal(
    fmtMetrics({ latency: 10 }, { latency: { format: "integer", label: "延迟", unit: "ms" } }),
    "延迟 10 ms",
  );
});

test("fmtTokens, scoreOf, and shortPath handle edge cases", () => {
  assert.equal(fmtTokens(0), "0");
  assert.equal(fmtTokens(null), "0");
  assert.equal(fmtTokens(1234567), "1,234,567");

  assert.equal(scoreOf(null), null);
  assert.equal(scoreOf({ other: 1 }), null);
  assert.equal(scoreOf({ l1_composite: 0.4 }), 0.4);
  assert.equal(scoreOf({ score: 0.9, f1: 0.5, correct: 0.2 }), 0.9);
  assert.equal(scoreOf({ f1: 0.8, correct: 0.2 }), 0.8);

  assert.equal(shortPath(""), "");
  const exact = "a".repeat(66);
  assert.equal(shortPath(exact), exact);
  const long = `prefix/${"b".repeat(70)}`;
  const shortened = shortPath(long);
  assert.equal(shortened.length, 66);
  assert.ok(shortened.startsWith("…"));
  assert.ok(shortened.endsWith(long.slice(-65)));
});
