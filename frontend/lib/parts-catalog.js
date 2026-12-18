/**
 * 可打印校准件与实用件清单（数字孪生 T5-3）。
 *
 * 数据与 tools/sculta/parts-README.md 的参数手册同步维护；
 * frontend/tests/sculta-parts.test.js 保证：
 * - 每个变体的 file 都能在 frontend/public/parts/ 找到对应 STL；
 * - public/parts/ 下的每个 STL 都登记在本清单；
 * - 每个件在 parts-README.md 都有条目（id 与文件名出现）。
 *
 * 产物由 tools/sculta/build.mjs 生成（lint + sculta eval 导出 STL + 自检），
 * 生成后入库提交，全新 checkout 无需本地装 sculta 即可下载。
 */

/**
 * 校准/实用件目录。
 * category: "calibration"=校准件 / "practical"=实用件
 * variants: 预生成变体（T7-3 起另支持按参数动态生成，见 /sculta/parts）
 * params: 建议打印参数（与 parts-README.md「每件建议参数」一致）
 * observations: 预期观察点
 * presetHint: 与 studio 预设（GET /studio/presets?category=filament）的对照字段
 */
export const PARTS_CATALOG = [
  {
    id: "temp-tower",
    name: "温度塔",
    category: "calibration",
    purpose: "阶梯塔逐段变温打印，选定耗材最干净的最高打印温度。",
    variants: [
      { id: "5seg", file: "temp-tower-5.stl", label: "5 段 · PLA（10mm/段）" },
      { id: "8seg", file: "temp-tower-8.stl", label: "8 段 · PETG/ABS（10mm/段）" }
    ],
    params: [
      "温度自下而上每段 -10°C（5 段 220→200，8 段 240→170）",
      "速度 ≤ 150 mm/s，层高 0.2mm",
      "Bambu Studio 高度范围修饰按段设温"
    ],
    observations: [
      "每段表面光泽与台阶悬垂是否发毛",
      "取表面最干净且悬垂不发毛的最高段为日常温度"
    ],
    presetHint: "nozzle_temperature 落在发毛段则下调 5°C 重验"
  },
  {
    id: "flow-test",
    name: "流量校准件",
    category: "calibration",
    purpose: "5 个单墙方块按 90%~110% 流量打印，卡尺量壁厚定流量系数。",
    variants: [{ id: "default", file: "flow-test.stl", label: "标准（5 方块）" }],
    params: [
      "仅外壁 1 层、关顶底与填充，逐对象设流量 90/95/100/105/110%",
      "0.4 喷嘴，常用温度"
    ],
    observations: [
      "壁厚 = 0.45mm 的流量即校准值（过厚左移、过薄右移）"
    ],
    presetHint: "校准值 ÷ 100 对照档案 filament_flow_ratio"
  },
  {
    id: "pa-tower",
    name: "PA 回抽测试件",
    category: "calibration",
    purpose: "6 根分段柱跨缝拉丝，检验 PA（压力提前）/回抽设置。",
    variants: [{ id: "default", file: "pa-tower.stl", label: "标准（跨缝 0.4~2.4mm）" }],
    params: ["常用温度与移动参数，无需变参"],
    observations: [
      "左 3 柱（0.4/0.8/1.2mm 缝）应基本无拉丝",
      "接缝鼓包=PA 过度，缺口=PA 不足"
    ],
    presetHint: "调整后对照档案 pressure_advance 复验"
  },
  {
    id: "vfa-block",
    name: "VFA 振纹方块",
    category: "calibration",
    purpose: "竖板分段提速打印，找当前机械状态下的振纹速度阈值。",
    variants: [{ id: "default", file: "vfa-block.stl", label: "标准（竖板+竖肋）" }],
    params: [
      "PLA，层高 0.2mm",
      "高度范围修饰每 20mm 提速一档：60→100→150→200 mm/s"
    ],
    observations: [
      "竖板大平面周期性细纹出现的速度档位即实用速度上限"
    ],
    presetHint: "结合档案 max_speed / accel 校对"
  },
  {
    id: "first-layer",
    name: "首层测试件",
    category: "calibration",
    purpose: "Ø120 薄盘 + 标记格专测首层挤线、调平补偿与边缘锐利度。",
    variants: [{ id: "default", file: "first-layer.stl", label: "标准（Ø120 薄盘）" }],
    params: [
      "首层层高 0.2mm，前 2 层关风扇",
      "床温按耗材默认"
    ],
    observations: [
      "盘面挤线连续无缝（缺线=离床远，亮痕=过近）",
      "中心与四角一致性反映调平补偿"
    ],
    presetHint: "无需对照预设；结论反映床面与 Z 补偿"
  },
  {
    id: "spool-holder",
    name: "壁挂料盘支架",
    category: "practical",
    purpose: "壁挂悬挂 1kg 料盘（外径 ~200mm、厚 ~67mm、孔 ~Ø61mm 假设）。",
    variants: [{ id: "default", file: "spool-holder.stl", label: "标准（Ø56 轴 + 端挡盘）" }],
    params: [
      "PETG/PLA+，4 圈壁 30% 填充，加 brim",
      "底板 4 个 Ø5.2 孔，孔距 70×50mm"
    ],
    observations: [
      "轴根部无层间开裂；悬挂 24h 蠕变目检"
    ],
    presetHint: null
  },
  {
    id: "nozzle-dock",
    name: "喷嘴清理件",
    category: "practical",
    purpose: "针梳座：6×2 清理针孔 + 3 个喷嘴暂存槽。",
    variants: [{ id: "default", file: "nozzle-dock.stl", label: "标准（50×40×14）" }],
    params: ["PLA 默认参数，无需支撑；先做好首层校准再打"],
    observations: [
      "Ø1.6 针孔对 0.4~1.0mm 通针应有阻尼不松脱"
    ],
    presetHint: null
  }
];

/**
 * 按件 id + 变体 id 解析 STL 文件名；未找到返回 null（调用方决定报错方式）。
 */
export function variantFileName(partId, variantId) {
  const part = PARTS_CATALOG.find((p) => p.id === partId);
  if (!part) return null;
  const variant = part.variants.find((v) => v.id === variantId);
  return variant ? variant.file : null;
}

/**
 * 下载文件名生成（纯函数）：<a download> 属性用。
 * 取路径最后一节并保证 .stl 后缀；非法输入回退为 parts-download.stl。
 */
export function downloadFileName(file) {
  const raw = String(file ?? "").trim();
  const base = raw.split("/").pop() || "";
  if (!base) return "parts-download.stl";
  return base.endsWith(".stl") ? base : `${base}.stl`;
}
