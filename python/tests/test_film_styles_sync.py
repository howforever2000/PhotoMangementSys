"""胶片风格「单一真相源」同步护栏（jp_fresh 漏进下拉的回归）。

背景：`film_styles.NEW_STYLES` 是 UI 目录的真值，但 `op_catalog.json` 的
`local_film.params.lut.values` 是**参数夹取的真值**（`catalog._norm_one` 只认
这份枚举）。两份声明漂移时症状是**静默的**：

  - 前端下拉按 `workbenchPlan.FILM_LUTS` 渲染 → 出现 `jp_fresh`；
  - 提交后 `norm_params` 在 `op_catalog` 的 values 里找不到它 → 静默夹回默认
    `provia_base`，用户以为选了「日系清新」，出图却是「富士自然」。

这份测试钉三件事：
  1. `NEW_STYLES` 里每一套都必须出现在 `op_catalog.local_film.lut.values`；
  2. `film_styles.catalog()` 的非 legacy 目录必须与 `NEW_STYLES` 逐条相同（顺序也相同）；
  3. `norm_params` 必须原样接受 `jp_fresh`，不得回落默认值。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "python"))

from ai_studio import catalog, film_styles  # noqa: E402


class TestFilmStyleCatalogSync(unittest.TestCase):
    def _backend_values(self):
        spec = catalog.op_spec("local_film")
        self.assertIsNotNone(spec, "op_catalog 缺 local_film 算子")
        return [str(v) for v in spec["params"]["lut"]["values"]]

    def test_new_styles_all_present_in_op_catalog(self):
        values = self._backend_values()
        missing = [sid for sid in film_styles.NEW_STYLES if sid not in values]
        self.assertFalse(
            missing,
            f"NEW_STYLES 里这些风格不在 op_catalog.local_film.lut.values（会被静默夹成默认值）: {missing}",
        )

    def test_jp_fresh_is_a_new_style_and_accepted(self):
        self.assertIn("jp_fresh", film_styles.NEW_STYLES)
        self.assertIn("jp_fresh", film_styles.NAMES)
        normed = catalog.norm_params("local_film", {"lut": "jp_fresh"})
        self.assertEqual(normed["lut"], "jp_fresh", "jp_fresh 被 norm_params 夹成了默认值")

    def test_catalog_non_legacy_matches_new_styles(self):
        non_legacy = [entry["id"] for entry in film_styles.catalog() if not entry.get("legacy")]
        self.assertEqual(
            non_legacy,
            list(film_styles.NEW_STYLES),
            "catalog() 的非 legacy 目录与 NEW_STYLES 不一致（前端目录会漂移）",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
