import assert from "node:assert/strict";
import { test } from "node:test";
import { artworkLabel, createRecognitionLogger } from "../src/visit-log.ts";

test("title이 있으면 title, null이면 artwork_id를 쓴다", () => {
  assert.equal(artworkLabel({ artwork_id: "a1", title: "별이 빛나는 밤" }), "별이 빛나는 밤");
  assert.equal(artworkLabel({ artwork_id: "a1", title: null }), "a1");
  assert.equal(artworkLabel(null), "없음");
});

test("같은 작품·outcome이 반복되면 한 번만 로그한다", () => {
  const next = createRecognitionLogger();
  const artwork = { artwork_id: "a1", title: "모나리자" };
  assert.match(next(artwork, "RECOGNIZED"), /작품=모나리자/);
  assert.equal(next(artwork, "RECOGNIZED"), null);
  assert.equal(next({ ...artwork }, "RECOGNIZED"), null);
});

test("작품 또는 outcome이 바뀌면 새 로그를 남긴다", () => {
  const next = createRecognitionLogger();
  next({ artwork_id: "a1", title: "모나리자" }, "RECOGNIZED");
  assert.match(next({ artwork_id: "a2", title: "절규" }, "RECOGNIZED"), /작품=절규/);
  assert.match(next(null, "UNKNOWN"), /작품=없음 · UNKNOWN/);
  assert.match(next({ artwork_id: "a2", title: "절규" }, "RECOGNIZED"), /작품=절규/);
});

test("title이 null이면 artwork_id로 로그한다", () => {
  const next = createRecognitionLogger();
  assert.match(next({ artwork_id: "a9", title: null }, "RECOGNIZED"), /작품=a9/);
});

test("프레임 번호는 로그에 포함하지 않는다", () => {
  const next = createRecognitionLogger();
  assert.doesNotMatch(next({ artwork_id: "a1" }, "RECOGNIZED"), /프레임/);
});
