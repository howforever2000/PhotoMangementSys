/**
 * `utils/modelCatalog.ts` 单元测试（FEAT-165）
 *
 * 这份判定决定「扫描侧模型列表里出不出现创意工坊的模型」——
 * 判反了用户会在扫描设置里看到两个从没用过的超分模型，或者工坊里下不到自己的模型。
 */
import { describe, test } from "node:test";
import assert from "node:assert/strict";

import {
  DEPTH_MODEL_DOWNLOAD,
  downloadNameOf,
  downloadNamesOf,
  PYTHON_MODEL_DOWNLOAD,
  isRuntimeComponent,
  isWorkshopModel,
  modelsInArea,
} from "./modelCatalog.ts";

const LIST = [
  { name: "person-det" },
  { name: "local-esrgan" },
  { name: "chinese-clip-fp32" },
  { name: "local-faceparse" },
  { name: "openvino-runtime" },
  { name: "ocr" },
];

describe("isWorkshopModel", () => {
  test("local- 前缀算创意工坊", () => {
    assert.equal(isWorkshopModel("local-esrgan"), true);
    assert.equal(isWorkshopModel("local-faceparse"), true);
  });

  test("识别链路模型不算创意工坊", () => {
    assert.equal(isWorkshopModel("person-det"), false);
    assert.equal(isWorkshopModel("chinese-clip-fp32"), false);
    assert.equal(isWorkshopModel("openvino-runtime"), false);
  });
});

describe("isRuntimeComponent", () => {
  test("OpenVINO 运行时是组件不是模型", () => {
    assert.equal(isRuntimeComponent("openvino-runtime"), true);
    assert.equal(isRuntimeComponent("ocr"), false);
  });
});

describe("modelsInArea", () => {
  test("scan 分区只留识别链路模型", () => {
    assert.deepEqual(
      modelsInArea(LIST, "scan").map((d) => d.name),
      ["person-det", "chinese-clip-fp32", "ocr"],
    );
  });

  test("workshop 分区只留本地增强模型", () => {
    assert.deepEqual(
      modelsInArea(LIST, "workshop").map((d) => d.name),
      ["local-esrgan", "local-faceparse"],
    );
  });

  test("运行时组件在两个分区里都被剔除", () => {
    for (const area of ["scan", "workshop"] as const) {
      assert.equal(
        modelsInArea(LIST, area).some((d) => d.name === "openvino-runtime"),
        false,
      );
    }
  });

  test("空列表不炸，且保持入参顺序", () => {
    assert.deepEqual(modelsInArea([], "scan"), []);
    assert.deepEqual(modelsInArea([{ name: "local-esrgan" }, { name: "ocr" }], "scan"), [
      { name: "ocr" },
    ]);
  });
});

describe("PYTHON_MODEL_DOWNLOAD（Python id → Rust 下载注册名）", () => {
  test("每个映射值都是创意工坊分区的 local-* 注册名", () => {
    for (const name of Object.values(PYTHON_MODEL_DOWNLOAD)) {
      assert.equal(isWorkshopModel(name), true, `${name} 应该落在创意工坊分区`);
    }
  });

  test("深度模型（重打光 / 景深虚化共用）有登记", () => {
    assert.equal(downloadNameOf("depth_v2_small"), "local-depth-v2-small");
    assert.equal(DEPTH_MODEL_DOWNLOAD, "local-depth-v2-small");
    // 常量与映射同源：改映射不会让工作台的缺模型判定指向一个旧名字
    assert.equal(PYTHON_MODEL_DOWNLOAD.depth_v2_small, DEPTH_MODEL_DOWNLOAD);
  });

  test("已下线的人脸修复模型不再登记下载名", () => {
    assert.equal(downloadNameOf("gfpgan_1.4"), undefined);
  });

  test("未登记的 id 返回 undefined，不编假的下载名", () => {
    assert.equal(downloadNameOf("det_10g"), undefined);
    assert.equal(downloadNameOf(""), undefined);
  });

  test("downloadNamesOf 去重且保序，跳过未登记项", () => {
    assert.deepEqual(downloadNamesOf(["depth_v2_small", "real_esrgan_x4", "depth_v2_small"]), [
      "local-depth-v2-small",
      "local-esrgan",
    ]);
    assert.deepEqual(downloadNamesOf(["det_10g", "face_parsing_r34"]), ["local-faceparse"]);
    assert.deepEqual(downloadNamesOf([]), []);
  });
});
