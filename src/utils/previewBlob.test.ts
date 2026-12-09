import { test } from "node:test";
import assert from "node:assert/strict";
import {
  blobToDisplayUrl,
  canUseObjectURL,
  dataUrlToBlob,
  revokeDisplayUrl,
} from "./previewBlob.ts";

const JPEG_B64 = "data:image/jpeg;base64," + Buffer.from([1, 2, 3, 4, 5]).toString("base64");

test("dataUrlToBlob 解析出正确的 mime 与字节", async () => {
  const blob = dataUrlToBlob(JPEG_B64);
  assert.equal(blob.type, "image/jpeg");
  assert.equal(blob.size, 5);
  const arr = new Uint8Array(await blob.arrayBuffer());
  assert.deepEqual([...arr], [1, 2, 3, 4, 5]);
});

test("dataUrlToBlob 支持 png 与非 base64（URL 编码）data URL", () => {
  const png = "data:image/png;base64," + Buffer.from([255, 0, 128]).toString("base64");
  assert.equal(dataUrlToBlob(png).type, "image/png");
  assert.equal(dataUrlToBlob(png).size, 3);

  const plain = "data:text/plain,hello%20world";
  const blob = dataUrlToBlob(plain);
  assert.equal(blob.type, "text/plain");
  assert.equal(blob.size, "hello world".length);
});

test("dataUrlToBlob 对非法输入抛错", () => {
  assert.throws(() => dataUrlToBlob("no-comma-here"));
  assert.throws(() => dataUrlToBlob("notadata:image/jpeg;base64,AAAA"));
});

test("revokeDisplayUrl 只撤销 blob: URL，跳过 data/空值", () => {
  const revoked: string[] = [];
  const orig = (globalThis.URL as unknown as { revokeObjectURL?: (u: string) => void }).revokeObjectURL;
  (globalThis.URL as unknown as { revokeObjectURL: (u: string) => void }).revokeObjectURL = (u: string) =>
    revoked.push(u);
  try {
    revokeDisplayUrl("blob:http://localhost/abc");
    revokeDisplayUrl("data:image/jpeg;base64,AAAA");
    revokeDisplayUrl(null);
    revokeDisplayUrl("");
    assert.deepEqual(revoked, ["blob:http://localhost/abc"]);
  } finally {
    (globalThis.URL as unknown as { revokeObjectURL?: (u: string) => void }).revokeObjectURL = orig;
  }
});

test("blobToDisplayUrl 优先用 createObjectURL", () => {
  const orig = (globalThis.URL as unknown as { createObjectURL?: (b: Blob) => string }).createObjectURL;
  (globalThis.URL as unknown as { createObjectURL: (b: Blob) => string }).createObjectURL = () =>
    "blob:stub-url";
  try {
    const blob = new Blob([new Uint8Array([1])]);
    assert.equal(canUseObjectURL(), true);
    assert.equal(blobToDisplayUrl(blob, "data:fallback"), "blob:stub-url");
  } finally {
    (globalThis.URL as unknown as { createObjectURL?: (b: Blob) => string }).createObjectURL = orig;
  }
});

test("blobToDisplayUrl 在无 createObjectURL 时回退 dataURL", () => {
  const orig = (globalThis.URL as unknown as { createObjectURL?: (b: Blob) => string }).createObjectURL;
  delete (globalThis.URL as unknown as { createObjectURL?: (b: Blob) => string }).createObjectURL;
  try {
    const blob = new Blob([new Uint8Array([9])]);
    assert.equal(canUseObjectURL(), false);
    assert.equal(blobToDisplayUrl(blob, "data:fallback"), "data:fallback");
  } finally {
    if (orig) (globalThis.URL as unknown as { createObjectURL?: (b: Blob) => string }).createObjectURL = orig;
  }
});
