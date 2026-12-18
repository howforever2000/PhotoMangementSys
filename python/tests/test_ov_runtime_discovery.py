"""OpenVINO 运行时的**发现与解压**逻辑（BUG-2026-1108-007）。

这两个坑都不是"手滑"，而是产品行为错了：

1. **放错位置就静默**：zip 只在 `<模型目录>/_runtime` 被认，用户按 README 里
   `model.zip`「解压到安装根目录」的思路，把组件放到了 `<安装根目录>/_runtime`
   （差两级）→ 一句「NPU 不可用」，没有任何线索。仅对旧安装布局向上兼容两级。
2. **半成品目录被当成可用**：删除/杀毒打断过的 `ovrt` 仍会让
   `import openvino` "成功"（拿到 namespace package），直到 `ov.Core()` 才报
   `AttributeError: module 'openvino' has no attribute 'Core'`。
   现在检查 `openvino/__init__.py` 和原生扩展，不完整就重新解压。
"""

import os
import stat
import sys
import types
import zipfile

import pytest

from vcr import config, ov_backend as ovb


def _make_zip(path: str, with_init: bool = True) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("openvino/libs/dummy.txt", "x")
        if with_init:
            zf.writestr("openvino/__init__.py", "# fake\n")
            zf.writestr("openvino/_pyopenvino.cp312-win_amd64.pyd", "fake-pyd")


@pytest.fixture()
def install(tmp_path, monkeypatch):
    """造一个 <install>/vcr/models 的安装布局，并把 MODEL_DIR 指过去。"""
    models = tmp_path / "install" / "vcr" / "models"
    models.mkdir(parents=True)
    monkeypatch.setattr(config, "MODEL_DIR", str(models))
    monkeypatch.setattr(ovb, "_OV", None)
    monkeypatch.setattr(ovb, "_OV_ERROR", "")
    monkeypatch.setattr(ovb, "_OV_SOURCE", "")
    monkeypatch.setattr(ovb, "_DEVINFO", None)
    # 不依赖测试机是否装有 OpenVINO，也不加载测试机额外指定的组件。
    monkeypatch.delenv("VCR_OV_PATH", raising=False)
    monkeypatch.setitem(sys.modules, "openvino", None)
    return tmp_path / "install"


def test_search_roots_cover_install_root_and_vcr_dir(install):
    roots = [os.path.normcase(r) for r in ovb._runtime_search_roots()]
    assert os.path.normcase(str(install / "vcr" / "models" / "_runtime")) == roots[0]
    # 用户实测放错的那一层
    assert os.path.normcase(str(install / "_runtime")) in roots
    assert os.path.normcase(str(install / "vcr" / "_runtime")) in roots


def test_zip_at_install_root_is_accepted_and_extracted_to_canonical(install):
    """用户把 zip 放安装根目录 → 仍要能用，且解压归位到模型目录。"""
    _make_zip(str(install / "_runtime" / ovb.ZIP_NAME))
    got = ovb.ensure_runtime_extracted()
    canonical = os.path.join(str(install), "vcr", "models", "_runtime", ovb.RT_DIR)
    assert os.path.normcase(got) == os.path.normcase(canonical)
    assert ovb._is_runtime_dir(got)
    # 规范位置没有 zip，也不该留半成品
    assert not os.path.exists(os.path.join(canonical + ".partial", "openvino", "x"))


def test_canonical_zip_still_works(install):
    _make_zip(str(install / "vcr" / "models" / "_runtime" / ovb.ZIP_NAME))
    got = ovb.ensure_runtime_extracted()
    assert ovb._is_runtime_dir(got)


def test_half_extracted_dir_is_not_treated_as_ready(install):
    """只剩 openvino/libs 的残骸不能算「已安装」——必须重新解压。"""
    ovrt = install / "vcr" / "models" / "_runtime" / ovb.RT_DIR
    (ovrt / "openvino" / "libs").mkdir(parents=True)
    (ovrt / "openvino" / "libs" / "openvino.dll").write_text("x")
    assert not ovb._is_runtime_dir(str(ovrt))
    assert ovb.ensure_runtime_extracted() == ""      # 没有 zip 可解 → 空串，不装作可用

    # 补上 zip 后应能自愈（旧残骸被替换）
    _make_zip(str(install / "_runtime" / ovb.ZIP_NAME))
    got = ovb.ensure_runtime_extracted()
    assert ovb._is_runtime_dir(got)
    assert os.path.isfile(os.path.join(got, "openvino", "__init__.py"))


def test_no_zip_error_message_names_the_exact_path(install):
    """找不到时的错误必须自带「该放哪」，否则又是静默失败。"""
    ov, err, src = ovb.load_runtime()
    assert ov is None and src == ""
    assert ovb.ZIP_NAME in err
    assert os.path.normcase(os.path.join(str(install), "vcr", "models", "_runtime")) in os.path.normcase(err)


def test_app_data_layout_never_searches_parent_dirs(install, monkeypatch):
    models = install / "vcr-models"
    models.mkdir()
    monkeypatch.setattr(config, "MODEL_DIR", str(models))
    _make_zip(str(install / "_runtime" / ovb.ZIP_NAME))
    assert ovb._runtime_search_roots() == [str(models / "_runtime")]
    assert ovb.ensure_runtime_extracted() == ""


def test_namespace_and_loose_parent_packages_are_not_imported(install, monkeypatch):
    fake = types.ModuleType("openvino")
    monkeypatch.setitem(sys.modules, "openvino", fake)
    loose = install / "_runtime" / "ovrt" / "openvino"
    loose.mkdir(parents=True)
    (loose / "__init__.py").write_text("# fake")
    (loose / "_pyopenvino.pyd").write_bytes(b"fixture")
    before = sys.path.copy()
    assert ovb.load_runtime()[0] is None
    assert sys.path == before


@pytest.mark.parametrize("invalid", [
    "../outside.txt", "openvino/../../outside.txt", r"openvino\..\..\outside.txt",
    "/openvino/absolute.txt", "openvino/C:/bad.txt", "openvino/file:stream",
    "other_package/__init__.py", "openvino/NUL.txt", "openvino/.. /bad.txt",
])
def test_reject_unsafe_members_without_partial_install(install, invalid):
    root = install / "vcr" / "models" / "_runtime"
    path = root / ovb.ZIP_NAME
    _make_zip(str(path))
    with zipfile.ZipFile(path, "a") as zf:
        zf.writestr(invalid, "x")
    assert ovb.ensure_runtime_extracted() == ""
    assert list(root.iterdir()) == [path]
    assert not list(install.rglob("outside.txt"))


def test_reject_link_entry_and_empty_bindings(install):
    path = install / "_runtime" / ovb.ZIP_NAME
    _make_zip(str(path))
    with zipfile.ZipFile(path, "a") as zf:
        info = zipfile.ZipInfo("openvino/fake-link")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "../../")
    assert ovb.ensure_runtime_extracted() == ""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("openvino/__init__.py", "# fixture")
        zf.writestr("openvino/_pyopenvino.pyd", "")
    assert ovb.ensure_runtime_extracted() == ""


def test_corrupt_zip_never_replaces_old_files_and_next_valid_zip_repairs(install):
    root = install / "vcr" / "models" / "_runtime"
    marker = root / "ovrt" / "openvino" / "__init__.py"
    marker.parent.mkdir(parents=True)
    marker.write_bytes(b"# incomplete")
    archive = root / ovb.ZIP_NAME
    _make_zip(str(archive))
    archive.write_bytes(archive.read_bytes().replace(b"fake-pyd", b"bad-data"))
    assert ovb.ensure_runtime_extracted() == ""
    assert marker.read_bytes() == b"# incomplete"
    assert not list(root.glob("*.partial-*"))
    _make_zip(str(install / "vcr" / "_runtime" / ovb.ZIP_NAME))
    assert ovb.ensure_runtime_extracted() == str(root / "ovrt")
    assert marker.read_bytes() == b"# fake\n"


def test_never_extract_through_linked_root(install):
    outside = install / "external"
    outside.mkdir()
    root = install / "vcr" / "models" / "_runtime"
    try:
        root.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("创建符号链接需要额外权限")
    _make_zip(str(install / "_runtime" / ovb.ZIP_NAME))
    assert ovb.ensure_runtime_extracted() == ""
    assert list(outside.iterdir()) == []
