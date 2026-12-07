/**
 * 扫描分组工具 · 逐张识别清单（FEAT-239）
 *
 * 运行：node --experimental-strip-types --test src/utils/scanManifest.test.ts
 *
 * 钉住的是**与后端口径的一致性**：`organize_test_photos` 真的会
 *   {根}/{年份或「未知年份」}/{地点或「无地点」}/
 * 且地点里的 Windows 非法字符会被替换成 `_`。前端清单若与它漂移，
 * 用户照着清单核对就会发现「说好的目录跟真建的目录不一样」。
 */
import test from "node:test";
import assert from "node:assert/strict";
import {
  buildFolderTree,
  buildManifestRow,
  buildManifestRows,
  buildTargetDir,
  formatCoord,
  manifestStats,
  sanitizeFolder,
  toManifestTsv,
  MANIFEST_TSV_HEADER,
  UNKNOWN_PLACE,
  UNKNOWN_YEAR,
  type ManifestPhoto,
} from "./scanManifest.ts";

function photo(over: Partial<ManifestPhoto> = {}): ManifestPhoto {
  return {
    path: "D:\\photos\\IMG_0001.jpg",
    file_name: "IMG_0001.jpg",
    shoot_time: "2024-03-05 10:00:00",
    year: "2024",
    lat: 31.9213,
    lon: 107.6375,
    place: "四川省 · 达州市",
    ...over,
  };
}

test("文件夹名消毒：Windows 非法字符换成 _，其余原样", () => {
  assert.equal(sanitizeFolder("四川省 · 达州市:万源"), "四川省 · 达州市_万源");
  assert.equal(sanitizeFolder('a/b\\c*d?e"f<g>h|i'), "a_b_c_d_e_f_g_h_i");
  // 首尾空白要 trim（与后端 .trim() 一致）
  assert.equal(sanitizeFolder("  达州市  "), "达州市");
  // 普通字符不动
  assert.equal(sanitizeFolder("达州市"), "达州市");
});

test("坐标格式化：无 GPS 是破折号，有 GPS 带 N/S/E/W 四位小数", () => {
  assert.equal(formatCoord(null, null), "—");
  assert.equal(formatCoord(null, 107.6), "—");
  assert.equal(formatCoord(31.9213, 107.6375), "31.9213°N, 107.6375°E");
  assert.equal(formatCoord(-31.9213, -107.6375), "31.9213°S, 107.6375°W");
});

test("目标目录 = 根/年份/地点，年份与地点各自兜底", () => {
  assert.equal(
    buildTargetDir("D:\\photos", "2024", "四川省 · 达州市"),
    "D:\\photos\\2024\\四川省 · 达州市",
  );
  // 无年份 → 未知年份；无地点 → 无地点（都是后端的字面量）
  assert.equal(buildTargetDir("D:\\photos", UNKNOWN_YEAR, UNKNOWN_PLACE), "D:\\photos\\未知年份\\无地点");
  // 地点里的非法字符也要消毒
  assert.equal(buildTargetDir("D:\\photos", "2024", "达州:市"), "D:\\photos\\2024\\达州_市");
});

test("无拍摄时间的照片**照样有目标目录**（后端会移动它，不是不移动）", () => {
  const row = buildManifestRow("D:\\photos", photo({ year: null, shoot_time: null }));
  assert.equal(row.year, UNKNOWN_YEAR);
  assert.equal(row.yearUnknown, true);
  assert.equal(row.targetAbs, "D:\\photos\\未知年份\\四川省 · 达州市");
  assert.equal(row.targetRel, "未知年份\\四川省 · 达州市");
});

test("无地点的照片目标目录用「无地点」", () => {
  const row = buildManifestRow("D:\\photos", photo({ place: null }));
  assert.equal(row.place, UNKNOWN_PLACE);
  assert.equal(row.placeUnknown, true);
  assert.equal(row.targetAbs, "D:\\photos\\2024\\无地点");
});

test("相对目录只留 {年份}/{地点}，绝对目录含根目录", () => {
  const row = buildManifestRow("D:\\photos", photo());
  assert.equal(row.targetRel, "2024\\四川省 · 达州市");
  assert.equal(row.targetAbs, "D:\\photos\\2024\\四川省 · 达州市");
});

test("根目录末尾带分隔符时不产生双分隔符", () => {
  const row = buildManifestRow("D:\\photos\\", photo());
  assert.equal(row.targetAbs, "D:\\photos\\2024\\四川省 · 达州市");
  assert.equal(row.targetRel, "2024\\四川省 · 达州市");
});

test("POSIX 路径用 / 分隔", () => {
  const row = buildManifestRow("/mnt/photos", photo({ path: "/mnt/photos/a.jpg" }));
  assert.equal(row.targetAbs, "/mnt/photos/2024/四川省 · 达州市");
  assert.equal(row.targetRel, "2024/四川省 · 达州市");
});

test("统计：文件夹数按 {年份}/{地点} 去重，含未知年份", () => {
  const rows = buildManifestRows("D:\\photos", [
    photo({ path: "a.jpg", file_name: "a.jpg" }),
    photo({ path: "b.jpg", file_name: "b.jpg" }),
    // 同年同地 → 不新增文件夹
    photo({ path: "c.jpg", file_name: "c.jpg" }),
    // 无时间 → 未知年份，是另一个文件夹
    photo({ path: "d.jpg", file_name: "d.jpg", year: null, shoot_time: null }),
    // 无地点 → 无地点，是另一个文件夹
    photo({ path: "e.jpg", file_name: "e.jpg", place: null }),
  ]);
  const s = manifestStats(rows, 5);
  assert.equal(s.total, 5);
  assert.equal(s.withTime, 4);
  assert.equal(s.unknownYear, 1);
  assert.equal(s.withGps, 5);
  assert.equal(s.withPlace, 4);
  assert.equal(s.unknownPlace, 1);
  assert.equal(s.folderCount, 3);
});

test("TSV：表头 + 逐张一行，列序与表头一致", () => {
  const rows = buildManifestRows("D:\\photos", [photo()]);
  const lines = toManifestTsv(rows).split("\r\n");
  assert.equal(lines[0], MANIFEST_TSV_HEADER.join("\t"));
  assert.equal(lines.length, 2);
  const cells = lines[1].split("\t");
  assert.equal(cells.length, MANIFEST_TSV_HEADER.length);
  assert.equal(cells[0], "D:\\photos\\IMG_0001.jpg");
  assert.equal(cells[2], "2024");
  assert.equal(cells[3], "31.9213°N, 107.6375°E");
  assert.equal(cells[4], "四川省 · 达州市");
  assert.equal(cells[5], "D:\\photos\\2024\\四川省 · 达州市");
});

test("TSV：空清单只有表头", () => {
  assert.equal(toManifestTsv([]), MANIFEST_TSV_HEADER.join("\t"));
});

test("文件夹树：年 → 地点，年份倒序、地点按张数降序", () => {
  const rows = buildManifestRows("D:\\photos", [
    photo({ path: "a.jpg", file_name: "a.jpg", year: "2024", place: "达州市" }),
    photo({ path: "b.jpg", file_name: "b.jpg", year: "2024", place: "达州市" }),
    photo({ path: "c.jpg", file_name: "c.jpg", year: "2024", place: "成都市" }),
    photo({ path: "d.jpg", file_name: "d.jpg", year: "2023", place: "绵阳市" }),
  ]);
  const tree = buildFolderTree(rows);
  assert.equal(tree.length, 2);
  // 年份倒序：2024 在前
  assert.equal(tree[0].year, "2024");
  assert.equal(tree[0].count, 3);
  // 同年内地点按张数降序：达州市 2 在前
  assert.equal(tree[0].places[0].place, "达州市");
  assert.equal(tree[0].places[0].count, 2);
  assert.equal(tree[0].places[1].place, "成都市");
  assert.equal(tree[0].places[1].count, 1);
  assert.equal(tree[1].year, "2023");
});

test("文件夹树：兜底年份排最后，兜底地点有标记", () => {
  const rows = buildManifestRows("D:\\photos", [
    photo({ path: "a.jpg", file_name: "a.jpg" }),
    photo({ path: "b.jpg", file_name: "b.jpg", year: null, shoot_time: null }),
    photo({ path: "c.jpg", file_name: "c.jpg", place: null }),
  ]);
  const tree = buildFolderTree(rows);
  // 未知年份必须在最后
  assert.equal(tree[tree.length - 1].year, UNKNOWN_YEAR);
  assert.equal(tree[tree.length - 1].isUnknown, true);
  // 未知年份下的地点照常取真值（只是年份兜底，地点没兜底）
  const unknownYear = tree[tree.length - 1];
  assert.equal(unknownYear.places[0].place, "四川省 · 达州市");
  assert.equal(unknownYear.places[0].isUnknown, false);
  // 正常年份下的兜底地点（无地点）才有 isUnknown 标记
  const normal = tree.find((t) => !t.isUnknown)!;
  const noPlace = normal.places.find((p) => p.isUnknown)!;
  assert.equal(noPlace.place, UNKNOWN_PLACE);
});

test("文件夹树的路径与清单行的待移动目录一致（同源，不会打架）", () => {
  const rows = buildManifestRows("D:\\photos", [photo()]);
  const tree = buildFolderTree(rows);
  assert.equal(tree[0].path, rows[0].targetAbs);
  assert.equal(tree[0].places[0].path, rows[0].targetAbs);
});

test("文件夹树：空清单得到空树", () => {
  assert.deepEqual(buildFolderTree([]), []);
});
