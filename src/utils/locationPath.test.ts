/**
 * 地点字符串解析 + 省市两级桶（FEAT-229）
 *
 * 运行：node --experimental-strip-types --test src/utils/locationPath.test.ts
 *
 * 为什么值得单测：
 *   `albums.location` 有三种写入方（离线反查 / 联网兜底 / 用户手填），格式不统一，
 *   而左栏两级完全依赖解析结果 —— 解析错了不会报错，只会出现「中国」这种省、
 *   或者点某市点不出相册。这些只能靠断言钉住，截图看不出来。
 */
import test from "node:test";
import assert from "node:assert/strict";
import {
  UNKNOWN_LOCATION,
  buildLocationBuckets,
  hasCityLevel,
  matchesLocation,
  splitLocation,
} from "./locationPath.ts";

test("离线反查格式：省 · 市", () => {
  assert.deepEqual(splitLocation("四川省 · 达州市"), { province: "四川省", city: "达州市" });
});

test("直辖市只有省级：不把「北京市」当市又当省", () => {
  assert.deepEqual(splitLocation("北京市"), { province: "北京市", city: null });
});

test("直辖市的市辖区算第二级", () => {
  assert.deepEqual(splitLocation("北京市 · 朝阳区"), { province: "北京市", city: "朝阳区" });
});

test("联网兜底格式：丢掉国家段，取省和市", () => {
  assert.deepEqual(splitLocation("中国 · 四川省 · 达州市 · 宣汉县"), {
    province: "四川省",
    city: "达州市",
  });
});

test("Nominatim 逆序格式：市在前、省在后仍能纠正", () => {
  assert.deepEqual(splitLocation("达州市, 四川省, 中国"), {
    province: "四川省",
    city: "达州市",
  });
});

test("用户手填：只有一段时作为省级，不硬造市级", () => {
  assert.deepEqual(splitLocation("杭州"), { province: "杭州", city: null });
});

test("空值 / 纯空白 / 只有国家段 → null", () => {
  assert.equal(splitLocation(null), null);
  assert.equal(splitLocation(undefined), null);
  assert.equal(splitLocation("   "), null);
  assert.equal(splitLocation("中国"), null);
});

test("两级桶：计数含各级、未知地点排最后", () => {
  const buckets = buildLocationBuckets([
    "四川省 · 达州市",
    "四川省 · 成都市",
    "四川省 · 达州市",
    "浙江省 · 杭州市",
    null,
    "",
  ]);
  const provinces = buckets.map((b) => b.province);
  assert.equal(provinces[provinces.length - 1], UNKNOWN_LOCATION);
  const sichuan = buckets.find((b) => b.province === "四川省");
  assert.equal(sichuan?.count, 3);
  assert.deepEqual(
    sichuan?.cities.map((c) => [c.city, c.count]),
    [
      ["成都市", 1],
      ["达州市", 2],
    ],
  );
  const unknown = buckets[buckets.length - 1];
  assert.equal(unknown.count, 2);
  assert.deepEqual(unknown.cities, [{ city: null, count: 2 }]);
});

test("只有一个市时不展示第二级；有「其他地区」时才展示", () => {
  const [single] = buildLocationBuckets(["四川省 · 达州市", "四川省 · 达州市"]);
  assert.equal(hasCityLevel(single), false);

  const [mixed] = buildLocationBuckets(["四川省 · 达州市", "四川省"]);
  assert.equal(hasCityLevel(mixed), true);

  const [multi] = buildLocationBuckets(["四川省 · 达州市", "四川省 · 成都市"]);
  assert.equal(hasCityLevel(multi), true);
});

test("筛选：整省 / 具体市 / 未知地点", () => {
  assert.equal(matchesLocation("四川省 · 达州市", { province: "四川省", city: null }), true);
  assert.equal(matchesLocation("四川省 · 达州市", { province: "四川省", city: "达州市" }), true);
  assert.equal(matchesLocation("四川省 · 成都市", { province: "四川省", city: "达州市" }), false);
  assert.equal(matchesLocation(null, { province: UNKNOWN_LOCATION, city: null }), true);
  assert.equal(matchesLocation("四川省 · 达州市", { province: UNKNOWN_LOCATION, city: null }), false);
  assert.equal(matchesLocation("浙江省", { province: "四川省", city: null }), false);
});
