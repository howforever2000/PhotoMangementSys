"""胶片引擎与风格目录的回归测试（纯 numpy，秒级）。

覆盖的是「改代码时最容易踩坏」的四条契约：
  1. 老 id 默认仍走 LUT（重合时保留老的），且 LUT 路径逐位不变；
  2. 新 id 没有 .cube，选它自动切 film；显式 engine=lut 必须报错；
  3. 参数化输出高光截断 ≤0.5%（方案 v2 的硬门槛）；
  4. 强度连续性：look=1.0 与旧配方一致，strength=0 回到原图。
"""
from __future__ import annotations

import os
import sys
import unittest

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_studio import config, film_engine, film_render, film_styles, lutcube  # noqa: E402


def synth() -> np.ndarray:
    """构造一张同时含高光、阴影、蓝天与暖色的测试图（512×384）。"""
    h, w = 384, 512
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    r = 0.55 + 0.45 * np.sin(xx / 37.0)
    g = 0.50 + 0.35 * np.sin(yy / 29.0 + 1.1)
    b = 0.90 - 0.25 * (yy / h)
    img = np.stack([r, g, b], axis=-1)
    img[: h // 3, :, 2] = 1.0            # 顶部强光
    img[h // 2:, : h // 3, 0] = 0.95     # 左下暖块
    img[h // 2:, h // 2:, :] *= 0.08     # 右下极暗
    return np.clip(img * 255.0 + 0.5, 0, 255).astype(np.uint8)


class TestStyleCatalog(unittest.TestCase):
    """风格目录与 resolve 契约（2026-12-13 老滤镜下线后的口径）。

    背景：老 7 套 .cube + kodak_2383 已下线，只剩 6 套参数化风格。但老 id 是**已落盘的
    产物名**与老计划里写死的值，直接报错会让用户以前的方案整单跑不动，所以用 ALIASES
    映射到性格最接近的新风格。下面这组测试锁的就是这两件事：目录不含老的，
    但老的仍能出片。
    """

    def test_catalog_has_only_six_new_styles(self):
        cat = film_styles.catalog()
        self.assertEqual([c["id"] for c in cat], list(film_styles.NEW_STYLES))
        self.assertTrue(all(c["new"] and not c["legacy"] for c in cat))
        self.assertTrue(all(c["engine"] == "film" for c in cat))
        self.assertTrue(all(not c["hasLut"] for c in cat))

    def test_recipes_has_no_legacy_left(self):
        self.assertEqual(set(film_styles.RECIPES), set(film_styles.NEW_STYLES))
        for sid in ("provia", "velvia", "astia", "classic_chrome", "classic_neg",
                    "eterna", "nostalgic_neg", "kodak_2383"):
            self.assertNotIn(sid, film_styles.RECIPES, f"老风格 {sid} 应已下线")

    def test_legacy_ids_resolve_via_alias(self):
        """老 id 一个都不能报错：必须映射到存在的新风格上。"""
        for old, new in film_styles.ALIASES.items():
            eng, recipe = film_styles.resolve(old, "auto")
            self.assertEqual(eng, "film", f"{old} 应走参数化引擎")
            self.assertIs(recipe, film_styles.RECIPES[new], f"{old} 应映射到 {new}")
        self.assertEqual(len(film_styles.ALIASES), 8, "8 个老 id 都要有归属")

    def test_old_plan_engine_lut_degrades_silently(self):
        """老计划写着 engine=lut 不能报错 —— 能渲染的只有参数化引擎，静默降级。"""
        for eng_in in ("lut", "auto", "film", ""):
            eng, recipe = film_styles.resolve("velvia", eng_in)
            self.assertEqual(eng, "film")
            self.assertIn("gamma", recipe)

    def test_unknown_id_still_raises(self):
        with self.assertRaises(ValueError):
            film_styles.resolve("no_such_style", "auto")

    def test_new_ids_all_declare_adaptive_keys(self):
        """6 套必须同时声明肤色保护 / 场景收敛 / 曝光归一力度 —— 少了就是「不自适应」。"""
        for sid in film_styles.NEW_STYLES:
            r = film_styles.RECIPES[sid]
            self.assertGreater(r.get("skin_protect", 0.0), 0.3, f"{sid} 缺肤色保护")
            self.assertGreater(r.get("color_look", 0.0), 0.0, f"{sid} 缺场景收敛")
            self.assertLess(r.get("exp_norm", 0.8), 0.8, f"{sid} 曝光归一不该用老口径")

    def test_default_style_is_new_baseline(self):
        eng, recipe = film_styles.resolve("", "auto")
        self.assertEqual(eng, "film")
        self.assertEqual(recipe["name"], film_styles.RECIPES["provia_base"]["name"])

    def test_no_cube_files_shipped(self):
        """.cube 数据已移出仓库；只剩 NOTICE.txt（第三方归属声明，必须保留）。"""
        d = os.path.join(os.path.dirname(config.__file__), "luts")
        if not os.path.isdir(d):
            self.skipTest("luts 目录不存在")
        names = os.listdir(d)
        self.assertFalse([n for n in names if n.endswith(".cube")], "不应再分发 .cube")
        self.assertIn("NOTICE.txt", names, "第三方 LUT 归属声明必须保留")


class TestLutPathUnchanged(unittest.TestCase):
    """原「engine=lut 与 apply_cube 逐位一致」契约已随 LUT 路径一起下线（2026-12-13）。

    `lutcube.apply_cube` 本体保留 —— 自动调色 / 参考调色 / 点融合还在用它，
    但胶片模拟不再走它，所以这里不再有「两条路逐位对齐」可测。
    """

    def test_lutcube_still_available_for_other_tools(self):
        self.assertTrue(hasattr(lutcube, "apply_cube"))
        self.assertTrue(hasattr(lutcube, "apply_grain"))
        self.assertTrue(hasattr(lutcube, "apply_vignette"))


class TestFilmOutput(unittest.TestCase):
    def test_clip_budget(self):
        rgb = synth()
        for sid in film_styles.NEW_STYLES + ("kodak_2383", "provia"):
            out, meta = film_render.apply(rgb, {"style": sid, "engine": "film"})
            clip = float((out >= 254).any(axis=2).mean() * 100.0)
            self.assertEqual(meta["engine"], "film")
            self.assertLessEqual(clip, 0.5, f"{sid} 高光截断 {clip:.2f}% 超门槛")

    def test_strength_zero_returns_source(self):
        rgb = synth()
        out, _ = film_render.apply(rgb, {"style": "portra400", "strength": 0.0})
        self.assertLessEqual(int(np.abs(out.astype(np.int16) - rgb.astype(np.int16)).max()), 1)

    def test_grade_only_on_film(self):
        rgb = synth()
        base, _ = film_render.apply(rgb, {"style": "kodak_2383"})
        graded, _ = film_render.apply(
            rgb, {"style": "kodak_2383", "grade": "teal_orange", "grade_strength": 1.0})
        diff = np.abs(graded.astype(np.int16) - base.astype(np.int16)).mean()
        self.assertGreater(diff, 0.5, "后调层没有生效")

    def test_look_is_continuous(self):
        rgb = synth()
        o1, _ = film_render.apply(rgb, {"style": "velvia", "engine": "film", "look": 1.0})
        o2, _ = film_render.apply(rgb, {"style": "velvia", "engine": "film", "look": 1.4})
        self.assertEqual(o1.shape, o2.shape)
        self.assertGreater(np.abs(o2.astype(np.int16) - o1.astype(np.int16)).mean(), 1.0)


class TestAdaptiveContract(unittest.TestCase):
    """新版 4 套的三条硬约束：脸不变色、无色照片不硬塞颜色、不替用户重新曝光。"""

    @staticmethod
    def _portrait(h: int = 384, w: int = 512) -> np.ndarray:
        """一块肤色（YCbCr 落在肤色域内）+ 一块蓝天 + 一块绿地的合成图。"""
        img = np.zeros((h, w, 3), dtype=np.float32)
        img[:, :] = [0.55, 0.62, 0.80]              # 蓝天底
        img[h // 2:, : w // 2] = [0.82, 0.62, 0.50]  # 左下肤色块
        img[h // 2:, w // 2:] = [0.35, 0.58, 0.28]  # 右下草地
        img += np.random.default_rng(3).normal(0.0, 0.01, img.shape)
        return np.clip(img * 255.0 + 0.5, 0, 255).astype(np.uint8)

    @staticmethod
    def _lab(rgb_u8: np.ndarray) -> np.ndarray:
        return film_engine._rgb01_to_lab(rgb_u8.astype(np.float32) / 255.0)

    def _skin_region(self, rgb: np.ndarray) -> np.ndarray:
        m = film_engine._skin_mask_from(rgb.astype(np.float32) / 255.0)
        return m > 0.5

    def test_skin_chroma_and_hue_are_preserved(self):
        """脸的彩度比应接近 1、色相偏移应 < 4°（旧实现是在脸上减饱和，2383 实测 0.818）。"""
        src = self._portrait()
        m = self._skin_region(src)
        self.assertGreater(int(m.sum()), 500, "合成图里没认出肤色块，测试无意义")
        l0 = self._lab(src)
        for sid in film_styles.NEW_STYLES:
            out, _ = film_render.apply(src, {"style": sid, "strength": 1.0})
            l1 = self._lab(out)
            c0 = np.hypot(l0[..., 1], l0[..., 2])[m]
            c1 = np.hypot(l1[..., 1], l1[..., 2])[m]
            h0 = np.degrees(np.arctan2(l0[..., 2], l0[..., 1]))[m]
            h1 = np.degrees(np.arctan2(l1[..., 2], l1[..., 1]))[m]
            ratio = float((c1 / np.maximum(c0, 1e-3)).mean())
            dh = float(np.abs((h1 - h0 + 180.0) % 360.0 - 180.0).mean())
            self.assertGreater(ratio, 0.92, f"{sid} 脸被减饱和到 {ratio:.3f}")
            self.assertLess(ratio, 1.12, f"{sid} 脸被加饱和到 {ratio:.3f}")
            self.assertLess(dh, 4.0, f"{sid} 脸色相偏了 {dh:.2f}°")

    def test_skin_is_protected_more_than_the_rest(self):
        """同一张图上，脸的色度变化必须明显小于非脸区域 —— 证明蒙版真的在起作用。"""
        src = self._portrait()
        m = self._skin_region(src)
        l0 = self._lab(src)
        out, _ = film_render.apply(src, {"style": "teal_orange", "strength": 1.0})
        l1 = self._lab(out)
        dab = np.hypot(l0[..., 1] - l1[..., 1], l0[..., 2] - l1[..., 2])
        self.assertLess(float(dab[m].mean()), float(dab[~m].mean()) * 0.6,
                        "脸的色度变化没有明显小于背景，蒙版没生效")

    def test_near_monochrome_photo_gets_no_colour(self):
        """近乎无色的照片不该被青橙硬塞颜色（color_look 场景收敛）。"""
        rng = np.random.default_rng(11)
        g = np.clip(0.45 + 0.25 * rng.normal(0, 1, (256, 320)), 0.02, 0.98)
        src = np.clip(np.stack([g, g, g], axis=-1) * 255.0, 0, 255).astype(np.uint8)
        for sid in film_styles.NEW_STYLES:
            out, _ = film_render.apply(src, {"style": sid, "strength": 1.0})
            x = out.astype(np.float32)
            spread = float((x.max(axis=2) - x.min(axis=2)).mean())
            self.assertLess(spread, 6.0, f"{sid} 给黑白照片塞了颜色（通道差 {spread:.1f}）")

    def test_bright_photo_is_not_pulled_dark(self):
        """曝光归一力度降低后，明亮照片的亮度中位数不该被大幅压暗（老口径实测 -10.7 级）。"""
        src = self._portrait()
        y0 = float(np.median(src.astype(np.float32) @ film_engine.LUMA))
        for sid in film_styles.NEW_STYLES:
            out, _ = film_render.apply(src, {"style": sid, "strength": 1.0})
            y1 = float(np.median(out.astype(np.float32) @ film_engine.LUMA))
            self.assertLess(abs(y1 - y0), 0.06 * 255.0,
                            f"{sid} 亮度中位数漂移 {y1 - y0:+.1f} 级")

    def test_look_and_strength_still_continuous(self):
        src = self._portrait()
        o1, _ = film_render.apply(src, {"style": "teal_orange", "look": 1.0})
        o2, _ = film_render.apply(src, {"style": "teal_orange", "look": 1.4})
        self.assertGreater(np.abs(o2.astype(np.int16) - o1.astype(np.int16)).mean(), 0.8)
        o0, _ = film_render.apply(src, {"style": "teal_orange", "strength": 0.0})
        self.assertLessEqual(int(np.abs(o0.astype(np.int16) - src.astype(np.int16)).max()), 1)


class TestLayering(unittest.TestCase):
    """层次感契约（2026-12-13）：滤镜不能比原图更平。

    用户口径：「加完滤镜层次感没有原图好了」。量化后确认是真的 —— 原图最亮 5%
    的像素彼此差 25.4 个色阶，出片后只剩 6.8 级（剩 27%），天空/云/白裙/浪花
    糊成一片。根因不是光晕（实测只贡献 0.8%），是胩部数学：旧 `_soft_shoulder`
    的渐近线恒小于 1（k=1.72 时封顶 227/255），且斜率衰减极快。

    这两条测试锁的就是「不许再退回去」：以后改曲线、改胩部、改曝光归一，
    只要又把高光或纹理压平，这里就会红。
    """

    @staticmethod
    def _backlit(h: int = 480, w: int = 640) -> np.ndarray:
        """明亮逆光场景：上部亮天空（带云带）+ 中部带波纹的水面 + 小块白裙。

        为什么不用 `synth()` / test_fixture_photos：那几张是纯色块，高光层根本
        没有内部差异（peak == median），测不出胩部压缩 —— 光晕与曲线都不会动。

        云带是必须的：第一版只有平滑天空渐变 + 一块纯白椭圆，最亮 5% 全是平坦区，
        算出的「高光内跨度」不对应真实照片的行为（在那种图上高光回归反而略差，
        与湖景/夜景 12/12 全正收益的结论相反）。加了亮度不一的云团后，与真实照片一致。
        """
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        sky = np.clip(1.0 - yy / (h * 0.45), 0.0, 1.0) ** 0.6
        img = np.empty((h, w, 3), dtype=np.float32)
        img[..., 0] = sky * 0.48 + 0.30
        img[..., 1] = sky * 0.66 + 0.22
        img[..., 2] = sky * 0.72 + 0.12
        # 云带：亮度各不相同的几团（这才是真实照片里「高光内部差异」的来源）。
        # 幅度必须小：天空本身已经 0.78~0.88，加 0.3 会全部夹到 255，反而变成一片死白。
        for cx, cy, r, amp in ((0.18, 0.10, 0.16, 0.035), (0.46, 0.06, 0.20, 0.090),
                               (0.72, 0.13, 0.14, 0.020), (0.88, 0.05, 0.11, 0.065)):
            d2 = ((xx / w - cx) ** 2 + (yy / h - cy) ** 2) / (r * r)
            img += (np.exp(-d2 * 2.2) * amp)[..., None]
        rip = 0.09 * np.sin(yy * 0.34 + 2.4 * np.sin(xx * 0.05))
        water = ((yy > h * 0.30) & (yy < h * 0.88)).astype(np.float32)
        img[..., 0] += water * (0.16 + rip * 0.7)
        img[..., 1] += water * (0.34 + rip * 0.9)
        img[..., 2] += water * (0.42 + rip * 1.1)
        skirt = ((xx - w * 0.56) ** 2 / (w * 0.07) ** 2
                 + (yy - h * 0.72) ** 2 / (h * 0.11) ** 2) < 1.0
        img[skirt] = 0.93
        return np.clip(img * 255.0 + 0.5, 0, 255).astype(np.uint8)

    @staticmethod
    def _y(img: np.ndarray) -> np.ndarray:
        x = img.astype(np.float32) / 255.0
        return 0.2126 * x[..., 0] + 0.7152 * x[..., 1] + 0.0722 * x[..., 2]

    @classmethod
    def _hp_sigma(cls, img: np.ndarray) -> float:
        """局部细节强度：原图减去自身大半径均值（积分图，O(1)/像素）的σ。"""
        y, r = cls._y(img), 12
        pad = np.pad(y, r, mode="reflect")
        c = np.cumsum(np.cumsum(pad, axis=0), axis=1)
        c = np.pad(c, ((1, 0), (1, 0)))
        k = 2 * r + 1
        box = (c[k:, k:] - c[:-k, k:] - c[k:, :-k] + c[:-k, :-k]) / (k * k)
        return float((y - box).std()) * 255.0

    def test_highlight_layering_is_not_destroyed(self):
        """最亮 5% 的层次不许崩到原图的一半以下（修复前只剩 27%）。

        阈值取 50%：保真率随**场景与风格**浮动，实测真实照片 71%~83%，
        这个合成逆光场景偏严（54%~78%）。要防的是回到 27% 那种崩坏，
        50% 离基线足够远，又不会因场景差异变成随机红灯。
        """
        src = self._backlit()
        y0 = self._y(src)
        top = y0 >= np.percentile(y0, 95.0)
        span0 = float(np.percentile(y0[top], 95.0) - np.percentile(y0[top], 5.0)) * 255.0
        self.assertGreater(span0, 10.0, "合成图高光层本来就平，测试无意义")
        for sid in film_styles.NEW_STYLES:
            out, _ = film_render.apply(src, {"style": sid, "engine": "film"})
            y1 = self._y(out)
            span1 = float(np.percentile(y1[top], 95.0) - np.percentile(y1[top], 5.0)) * 255.0
            self.assertGreater(
                span1, span0 * 0.50,
                f"{sid} 把高光层次压到 {span1:.1f} 级（原图 {span0:.1f}，"
                f"只剩 {span1 / span0 * 100:.0f}%）")

    def test_highlight_return_is_load_bearing(self):
        """高光回归必须真的在起作用：关掉它，真实照片上的高光层次应明显变差。

        为什么用真实照片而不是合成图：合成逆光图无论怎么造，都复现不了真实照片的
        高光分布 —— 早期版本（平滑天空渐变 + 纯白椭圆）甚至在「关掉回归」时指标更好，
        与湖景/夜景 12/12 全正收益的实测相反。拿合成图做这条断言只会得到一个假结论。

        为什么需要这条：保底比例那条（≥50%）只卡下限，万一哪天 `hi_return` 默认值
        被改掉、或者 `hi_top` 被夹错，保底值可能恰好还在，那就成了一条永远绿的假测试。
        """
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))), "night_city.jpg")
        if not os.path.isfile(path):
            self.skipTest("night_city.jpg 不在，跳过真实照片断言")
        src = np.asarray(Image.open(path).convert("RGB"), dtype=np.uint8)
        st = film_engine.analyze(src)
        y0 = self._y(src)
        top = y0 >= np.percentile(y0, 95.0)

        def span_of(**over) -> float:
            r = dict(film_styles.RECIPES["provia_base"])
            r.update(over)
            film_engine._FILM_LUT_CACHE.clear()
            out, _ = film_engine.render_lut(src, r, st)
            y1 = self._y(out)
            return float(np.percentile(y1[top], 95.0) - np.percentile(y1[top], 5.0)) * 255.0

        on, off = span_of(hi_return=1.0), span_of(hi_return=0.0)
        self.assertGreater(on, off * 1.25,
                           f"开={on:.1f} 关={off:.1f}，高光回归没起作用")

    def test_local_detail_is_not_softened(self):
        """局部细节不许比原图低 5% 以上（曲线把反差搬错方向时会掉在这里）。"""
        src = self._backlit()
        s0 = self._hp_sigma(src)
        for sid in film_styles.NEW_STYLES:
            out, _ = film_render.apply(src, {"style": sid, "engine": "film"})
            s1 = self._hp_sigma(out)
            self.assertGreater(s1, s0 * 0.95,
                               f"{sid} 局部细节掉了 {(1 - s1 / s0) * 100:.1f}%")


class TestColorPrinciples(unittest.TestCase):
    """色彩四原理（2026-12-09）：主色保留 / 互补去灰 / 分层 tone_shading。

    只锁「接线正确 + 不破坏既有契约」，具体数值（主色区更艳、互补区更淡）由视觉对比图验收。
    """

    def test_new_recipes_declare_principles(self):
        for sid in film_styles.NEW_STYLES:
            r = film_styles.RECIPES[sid]
            self.assertGreater(r.get("primary_keep", 0.0), 0.0, f"{sid} 缺主色保留")
            self.assertGreater(r.get("complement", 0.0), 0.0, f"{sid} 缺互补去灰")
            ts = r.get("tone_shading")
            self.assertIsInstance(ts, dict, f"{sid} 缺 tone_shading")
            for band in ("shadow", "mid", "high"):
                self.assertIn(band, ts, f"{sid} tone_shading 缺 {band}")
                self.assertEqual(len(ts[band]), 2, f"{sid} {band} 应为 (dh, ds)")

    def test_palette_detects_hues_on_colour_and_none_on_gray(self):
        st = film_engine.analyze(synth())
        self.assertTrue(st["palette"]["hues"], "彩色图没检测出主色")
        self.assertEqual(len(st["palette"]["hues"]), len(st["palette"]["weights"]))
        g = np.clip(0.45 + 0.2 * np.random.default_rng(2).normal(0, 1, (128, 128)), 0.02, 0.98)
        gray = np.clip(np.stack([g, g, g], -1) * 255.0, 0, 255).astype(np.uint8)
        self.assertEqual(film_engine.analyze(gray)["palette"]["hues"], [], "黑白图不该有主色")

    def test_tone_shading_wiring_changes_output(self):
        src = synth()
        stats = film_engine.analyze(src)
        base = dict(film_styles.RECIPES["teal_orange"])
        a, _ = film_engine.render(src, base, stats, seed=0)
        zero = dict(base)
        zero["tone_shading"] = {"shadow": (0.0, 0.0), "mid": (0.0, 0.0), "high": (0.0, 0.0)}
        film_engine._FILM_LUT_CACHE.clear()
        b, _ = film_engine.render(src, zero, stats, seed=0)
        self.assertFalse(np.array_equal(a, b), "tone_shading 没有生效")


class TestColorRoundTrip(unittest.TestCase):
    def test_srgb_tables(self):
        x = np.linspace(0.02, 0.98, 9, dtype=np.float32)
        self.assertLess(float(np.abs(film_engine.srgb_decode(film_engine.srgb_encode(x)) - x).max()),
                        1e-3)

    def test_lab_round_trip(self):
        rgb = synth()[:32, :32].astype(np.float32) / 255.0
        back = film_engine._lab_to_rgb01(film_engine._rgb01_to_lab(rgb))
        self.assertLess(float(np.abs(back - rgb).max()), 1e-3)


class TestHalation(unittest.TestCase):
    """光晕（FEAT-254）：频域双指数 PSF 的四条契约。

    为什么必须单测：光晕是**低频、低幅度**的一层（峰值只占 float 0~1 域的
    0.01~0.04），在缩略图上看不出来；改坏了也不会报错，只会“没效果”或
    “整张图发灰”，这两种都不容易被目视发现。
    """

    @staticmethod
    def _spot(h: int = 96, w: int = 128) -> np.ndarray:
        """深灰底 + 一个亮斑（亮斑半径随尺寸同比缩，便于做跨分辨率对比）。"""
        lin = np.full((h, w, 3), 0.04, dtype=np.float32)
        yy, xx = np.mgrid[0:h, 0:w]
        r = max(3, min(h, w) // 20)
        disc = (yy - h // 2) ** 2 + (xx - w // 2) ** 2 < r * r
        lin[disc] = 1.0
        return lin

    def test_strength_is_monotonic(self):
        """滑杆拉大 → 光晕只强不弱（单调性；滑杆手感全部靠这条）。"""
        lin = self._spot()
        sums = []
        for sc in (0.0, 0.5, 1.0, 1.5, 2.0):
            out = film_engine.add_halation(lin, 0.15, "glow", sc)
            sums.append(float(out.astype(np.float64).sum()))
        for a, b in zip(sums, sums[1:]):
            self.assertGreater(b, a, f"光晕不单调：{sums}")

    def test_scale_zero_is_noop(self):
        """倍数 0 = 完全关掉光晕，且逐位不动（界面拉到 0 不能残留暖色调）。"""
        lin = self._spot()
        self.assertTrue(np.array_equal(film_engine.add_halation(lin, 0.22, "glow", 0.0), lin))

    def test_flat_image_is_untouched(self):
        """平坦画面（无真正高光）不许整体提亮。

        靠的是 `glow - src` 的结构性保证（卷积核和恒为 1 → 纯色场卷积后等于自身），
        而不是百分位阈值 —— 阈值在纯色图上是退化的（p99.5 就等于画面亮度本身）。
        """
        for level in (0.002, 0.05, 0.18, 0.45, 0.90):
            lin = np.full((64, 64, 3), level, dtype=np.float32)
            out = film_engine.add_halation(lin, 0.22)
            self.assertTrue(np.array_equal(out, lin), f"纯色亮度 {level} 被光晕提亮了")

    def test_bright_region_on_dark_glows_outward(self):
        """「大面积亮部 + 暗背景」（白墙 / 窗口 / 逆光）必须往外漏光。

        这是用百分位阈值守卫最容易误杀的形态：亮面本身就占画面 25%，median 就等于
        亮面亮度，「peak/median 判平坦」会把它当纯色图挡掉，而它恰恰是光晕最该
        出现的场景。`glow - src` 结构下它自然通过。
        """
        h, w = 240, 320
        lin = np.full((h, w, 3), 0.03, dtype=np.float32)
        lin[h // 4: 3 * h // 4, w // 4: 3 * w // 4] = 0.9
        d = film_engine.add_halation(lin, 0.18)[..., 0] - lin[..., 0]
        self.assertGreaterEqual(float(d.min()), 0.0, "光晕出现了负增量（暗边）")
        near = float(d[h // 2, max(0, w // 4 - 9): w // 4 - 1].mean())
        far = float(d[h // 2, 4: max(5, w // 4 - 60)].mean())
        self.assertGreater(near, far * 4.0, f"墙外没漏光：近 {near:.5f} 远 {far:.5f}")
        self.assertLess(far, 2e-3, f"远处暗区被整体抬亮了：{far:.5f}")

    def test_relative_radius_is_resolution_invariant(self):
        """跨分辨率一致：图放大后光晕的**相对**半径不变。

        旧实现按像素基准定半径，缩略图与大图观感不同；频域版用「短边 × 比例」
        定 λ，这条守住这个口径。
        """
        def rel_radius(h: int, w: int) -> float:
            lin = self._spot(h, w)
            glow = np.maximum(film_engine.add_halation(lin, 0.15)[..., 0] - lin[..., 0], 0.0)
            tot = float(glow.sum())
            self.assertGreater(tot, 0.0)
            yy, xx = np.mgrid[0:h, 0:w]
            cy = (glow * yy).sum() / tot
            cx = (glow * xx).sum() / tot
            r = np.hypot(yy - cy, xx - cx)
            energy = np.bincount(np.digitize(r.ravel(), np.arange(0, w)).astype(int) - 1,
                                 weights=glow.ravel())
            cum = np.cumsum(energy) / tot
            return float(np.searchsorted(cum, 0.5)) / w

        # 只拿 ≥1200px 短边的尺寸测：λ_s 有 1.5px 的绝对下限（避免亚像素核），
        # 图片太小时下限会盖掉比例关系，那时本来就不可比。
        r1 = rel_radius(1200, 1600)
        r2 = rel_radius(2400, 3200)
        self.assertLess(abs(r1 - r2), 0.04, f"相对半径漂移过大：小图 {r1:.3f} / 大图 {r2:.3f}")

    def test_glow_covers_more_than_point_mode(self):
        """glow 模式（默认）覆盖范围必须比 point 模式（旧口径）大。

        旧实现只给最亮 1% 做光晕，8MP 实测峰值只有 0.003~0.013（1~3 个色阶）；
        这条确保默认已经换成「大面积亮部也起晕」的新口径。
        """
        lin = self._spot()
        glow = film_engine.add_halation(lin, 0.15, "glow")[..., 0] - lin[..., 0]
        point = film_engine.add_halation(lin, 0.15, "point")[..., 0] - lin[..., 0]
        self.assertGreater(float((glow > 1e-4).mean()), float((point > 1e-4).mean()))

    def test_wiring_changes_output(self):
        """管线穿透：film_render.apply 的 halation 参数入参生效。"""
        rgb = synth()
        base, _ = film_render.apply(rgb, {"style": "portra400", "engine": "film"})
        off, _ = film_render.apply(rgb, {"style": "portra400", "engine": "film", "halation": 0.0})
        more, meta = film_render.apply(
            rgb, {"style": "portra400", "engine": "film", "halation": 1.8})
        self.assertEqual(meta["halation"], 1.8)
        self.assertGreater(np.abs(base.astype(np.int16) - off.astype(np.int16)).mean(), 0.1,
                           "halation=0 与默认值没区别，参数没穿透")
        self.assertGreater(float(more.astype(np.float32).sum()), float(base.astype(np.float32).sum()),
                           "halation=1.8 没有比默认更亮")


if __name__ == "__main__":
    unittest.main()
