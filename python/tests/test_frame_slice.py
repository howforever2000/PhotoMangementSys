"""切图版式（FEAT-278）在渲染器里的口径。

`slice` 元素是「整张照片按画布 cover 后的一个窗口」：工作台预览走
`frame_render.render_mixed`，如果这里忽略 `slice`，同一张图就会被重复铺满每格
（用户口径：「单步工具对、工作台不对」）。这组用例把四宫格切成四块，逐块校验
落到的正是原图对应的象限。
"""

import sys
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ai_studio import frame_render  # noqa: E402

RED = (255, 0, 0)
GREEN = (0, 255, 0)
BLUE = (0, 0, 255)
YELLOW = (255, 255, 0)


def _quadrant_photo() -> Image.Image:
    """左上红、右上绿、左下蓝、右下黄 —— 切错象限一眼可见。"""
    im = Image.new("RGB", (400, 400), RED)
    d = ImageDraw.Draw(im)
    d.rectangle([200, 0, 399, 199], fill=GREEN)
    d.rectangle([0, 200, 199, 399], fill=BLUE)
    d.rectangle([200, 200, 399, 399], fill=YELLOW)
    return im


def _grid_doc(*, sliced: bool, indices=None) -> dict:
    els = []
    for r in range(2):
        for c in range(2):
            el = {
                "id": f"e{r}{c}",
                "type": "photo",
                "x": c * 0.5,
                "y": r * 0.5,
                "w": 0.5,
                "h": 0.5,
                "opacity": 1,
                "srcIndex": indices[r * 2 + c] if indices else 0,
                "fit": "cover",
                "radius": 0,
                "strokeWidth": 0,
                "strokeColor": "#111111",
            }
            if sliced:
                el["slice"] = True
            els.append(el)
    return {"version": 1, "ratio": "1:1", "bg": "#ffffff", "longEdge": 400, "elements": els}


def _render(doc: dict) -> Image.Image:
    return frame_render.render_mixed(doc, _quadrant_photo(), 0, [], {}, 0)


def _near(px, want, tol=24) -> bool:
    return all(abs(int(a) - int(b)) <= tol for a, b in zip(px[:3], want))


class FrameSliceRenderTest(unittest.TestCase):
    def test_slice_quadrants_match_source(self) -> None:
        """四个 slice 格各自露出原图对应的那一块（拼起来就是原图）。"""
        out = _render(_grid_doc(sliced=True))
        w, h = out.size
        self.assertEqual(w, h)
        cases = [
            (0, 0, RED),
            (0, 1, GREEN),
            (1, 0, BLUE),
            (1, 1, YELLOW),
        ]
        for r, c, want in cases:
            px = int((c + 0.5) / 2 * w), int((r + 0.5) / 2 * h)
            self.assertTrue(_near(out.getpixel(px), want), (r, c, out.getpixel(px)))

    def test_without_slice_each_cell_shows_whole_photo(self) -> None:
        """对照组：没有 `slice` 时每格都是整张图的 cover —— 这就是「四张一样的图」。"""
        out = _render(_grid_doc(sliced=False))
        w, h = out.size
        # 第一格内同时能看到原图左上（红）与右上（绿）→ 整张图被塞进了一格
        self.assertTrue(_near(out.getpixel((int(w * 0.15), int(h * 0.15))), RED))
        self.assertTrue(_near(out.getpixel((int(w * 0.35), int(h * 0.15))), GREEN))

    def test_missing_photo_leaves_cell_blank(self) -> None:
        """素材表只有 1 张时，`srcIndex` 超出的格子留底色，不重复当前张。

        与前端画布「空着的格子留底色」同口径；此前会回落成当前张，
        工作台里就成了「四格同一张图」。
        """
        out = _render(_grid_doc(sliced=False, indices=[0, 1, 2, 3]))
        w, h = out.size
        white = (255, 255, 255)
        self.assertTrue(_near(out.getpixel((int(w * 0.15), int(h * 0.15))), RED))
        # 第 2/3/4 格（srcIndex 1..3 不存在）都是底色白
        for fx, fy in ((0.65, 0.15), (0.15, 0.65), (0.65, 0.65)):
            self.assertTrue(_near(out.getpixel((int(w * fx), int(h * fy))), white, tol=6))


if __name__ == "__main__":
    unittest.main()
