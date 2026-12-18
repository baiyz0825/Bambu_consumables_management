# 可打印校准件与实用件参数手册（T5-3）

产物由 `tools/sculta/scripts/parts/*.pipe` 经 `npm run build`（sculta 0.4.7）
编译为二进制 STL，输出到 `frontend/public/parts/` 并入库；前端在
「生产 → 校准与实用件」页面（`/production/parts`）提供下载与参数对照，
清单数据在 `frontend/lib/parts-catalog.js`（与本章表格同步维护，测试
`frontend/tests/sculta-parts.test.js` 保证两边一致）。

T7-3 起页面另提供「自定义参数生成」：后端按
`backend/app/resources/sculta_parts.json` 的固定模板与数值范围校验后调用外部
Sculta CLI，在临时目录生成 STL 并直接返回下载，不覆盖 `frontend/public/parts/`
静态产物。本机开发自动使用仓库内 CLI；容器镜像默认不含 CLI，此时只保留静态
下载，或由部署方通过 `SCULTA_CLI` 提供外部可执行文件。

## 打印流程（T5-3c）

1. 在 `/production/parts` 下载对应 STL；
2. 用 **Bambu Studio** 导入 STL → 按「每件建议参数」设置耗材与温度；
3. 需要按高度变参的件（温度塔 / VFA）用 Studio 的**高度范围修饰
   （Height range modifier）**分段设置温度/速度；
4. 切片 → 导出 3MF → 打印；
5. 若要把打印过程接入数字孪生：将 Studio 另存/导出的 3MF 走
   「合盘向导」的**登记入口**（`POST /plate-merger/artifacts`，
   kind=source_3mf）——注意该接口只接受 Bambu 3MF（含逐层索引），
   **本管线直接下载的 STL 不能登记**，sculta 0.4.7 虽支持导出通用
   3MF，但缺 Bambu 私有层索引结构，登记会被 422 拒绝；
6. `POST /plate-merger/artifacts/{id}/slice`（本机 Bambu Studio CLI）
   可对登记后的 3MF 直接切片（🧪 macOS CLI 受上游缺陷阻断，见 T4-5）。

## 校准件（T5-3a）

### temp-tower-5 / temp-tower-8 —— 温度塔

| 变体 | 文件 | 段数/段高 | 建议耗材 |
|---|---|---|---|
| 5 段 | `temp-tower-5.stl` | 5 段 × 10mm（总高 50） | PLA |
| 8 段 | `temp-tower-8.stl` | 8 段 × 10mm（总高 80） | PETG / ABS / ASA |

- **温度对照**：自下而上每段温度递减 10°C。
  - 5 段（PLA）：220 / 215 / 210 / 205 / 200 °C；
  - 8 段（PETG/ABS）：240 / 230 / 220 / 210 / 200 / 190 / 180 / 170 °C
    （ABS 按同表偏移 +20）。
- **其它参数**：速度 ≤ 150 mm/s；层高 0.2mm；冷却风扇按耗材默认。
- **操作**：Studio 中按高度范围修饰，每 10mm 设一段温度。
- **观察点**：每段表面光泽、悬垂角（段间台阶侧面）、拉丝与塌角。
  选**表面最干净且台阶悬垂不发毛**的最高段为日常打印温度。
- **对照预设**：`GET /studio/presets?category=filament` 查看当前档案的
  `nozzle_temperature` 落在哪一段——若落在发毛段，下调 5°C 重打本塔
  上半段复验；结论可在设置页「Bambu Studio 预设 → 校准结果写回」写入
  对应耗材预设（T7-4，写前强制备份，可回滚）。

### flow-test —— 流量校准件（单墙方块阵列）

| 文件 | 结构 | 建议 |
|---|---|---|
| `flow-test.stl` | 底板 + 5 个单墙开口方块（壁 0.45mm ≈ 1 线宽） | 常用耗材任一，0.4 喷嘴 |

- **参数**：温度=常用段；**壁生成器只打 1 条线**（Studio：仅外壁 1 层、
  关闭顶底填充、关闭填充）；5 个方块自左到右对应流量
  **90% / 95% / 100% / 105% / 110%**（按对象逐个设置流量系数）。
- **观察点**：卡尺量各方块壁厚，等于 0.45mm 的流量即校准值；壁厚过厚
  （>0.47）往左取，过薄（<0.43）往右取。
- **对照预设**：校准值 ÷ 100 对应档案 `filament_flow_ratio`，可在设置页
  「Bambu Studio 预设 → 校准结果写回」填写并写回（T7-4）。

### pa-tower —— PA 回抽测试件（分段柱拉丝）

| 文件 | 结构 | 建议 |
|---|---|---|
| `pa-tower.stl` | 6 根 4 段柱，跨缝 0.4~2.4mm 自左到右递增 | 常用耗材常用温度 |

- **参数**：直线/簷纹移动按档案默认；本件不需要变参。
- **观察点**：跨缝拉丝：缝隙越大拉丝越明显，但**左 3 柱（0.4/0.8/1.2）
  应基本无丝**；柱面接缝处凹凸反映 PA 补偿过度/不足（过度=两端鼓包，
  不足=缺口）。调 PA 后重打对比。
- **对照预设**：档案 `pressure_advance` 数值调整后以本件复验。

### vfa-block —— VFA 振纹方块（测试）

| 文件 | 结构 | 建议 |
|---|---|---|
| `vfa-block.stl` | 底板 + 薄墙竖板 + 竖肋 | PLA，0.2 层高 |

- **参数**：Studio 高度范围修饰，自下而上每 20mm 提一档速度
  （60 → 100 → 150 → 200 mm/s）。
- **观察点**：竖板大平面上的周期性细纹（振纹/VFA）：低段应干净；
  出现振纹的速度阈值即当前机械状态下的实用速度上限。竖肋作高度基准。

### first-layer —— 首层测试件（薄盘 + 标记格）

| 文件 | 结构 | 建议 |
|---|---|---|
| `first-layer.stl` | Ø120×1mm 薄盘 + 5×5 抬起标记格 | 常用耗材，首层专测 |

- **参数**：首层层高 0.2mm（薄盘正好 1 层 + 标记格 0.4/0.6 处第二层）；
  关闭风扇前 2 层；床温按耗材默认。
- **观察点**：盘面挤线是否连续无缝（缺线=离床过远/挤出不均）、
  无亮痕堆积（过近）；标记格边缘锐利度；中心 vs 四角一致性（调平补偿）。

## 实用件（T5-3b）

### spool-holder —— 壁挂料盘支架

| 文件 | 适配假设 | 建议 |
|---|---|---|
| `spool-holder.stl` | Bambu 常规 1kg 盘：外径 ~200mm、厚 ~67mm、**中心孔 ~Ø61mm**（仓库内无料盘规格常量，按公开规格假设；换品牌盘请先量孔径） | PETG/PLA+，4 圈壁，30% 填充 |

- **参数**：竖直打印（底板贴床），加 **brim**（悬臂轴结构）；
  Ø56 轴穿 Ø61 盘孔，Ø68 端挡盘防滑出；底板 4 个 Ø5.2 沉头螺丝孔
  （M5 自攻/膨胀栓，孔距 70×50mm）。
- **观察点**：轴根部无层间开裂；承重悬挂 24h 蠕变目检。

### nozzle-dock —— 喷嘴清理件（针梳座）

| 文件 | 结构 | 建议 |
|---|---|---|
| `nozzle-dock.stl` | 6×2 Ø1.6 贯穿孔（清理针）+ 3 个 Ø15.2×11 槽（喷嘴） | PLA 即可，打印无需支撑 |

- **参数**：默认耗材参数；孔阵列精度靠 XY 补偿，首层校准好后再打。
- **用途**：清理针（0.4/0.6/0.8/1.0 通针）用完插回孔内防丢；
  热端喷嘴口朝下插入圆槽暂存，防滚落积灰。

## 构建与校验（T5-3c）

- `cd tools/sculta && npm install && node build.mjs`：对
  `scripts/parts/*.pipe` 执行与 twin GLB 同样的 lint 前置，然后
  `sculta eval --scene --out <name>.stl`（**sculta 0.4.7 原生支持 STL 导出**，
  依据输出扩展名选择格式，坐标即 mm，无需外部转换器）；
- STL 自检：80 字节头以 `sculta` 起始 + uint32 三角数 + 50B/三角长度
  一致、三角数 > 0、顶点有限、网格最低点 z ≥ 0（打印朝向正确）；
- 产物上限：单文件 < 2MB、合计 < 10MB（当前 8 件共 ~339KB）；
- `node build.mjs --check` 只 lint + 校验已有产物；
- `node check-parametric-parts.mjs`（或 `npm run check:parts`）对后端参数化模板的
  默认/全最小/全最大三组运行真实 CLI 并校验 STL（当前 7 类 × 3 = 21 组）。

## 动态参数生成 API（T7-3）

- `GET /sculta/parts`：返回 Sculta CLI 可用性、运行边界、7 类件的参数名/类型/
  默认值/最小/最大值/步长；
- `POST /sculta/parts/generate`：请求体 `{"part_id": "...", "params": {...}}`，
  成功返回 `model/stl` 附件（`Content-Disposition` 文件名如
  `spool-holder-custom.stl`），并带 `X-Sculta-Triangles` / `X-Sculta-Size` /
  `X-Sculta-Elapsed` 响应头；
- 错误：未知件 404、参数非法/越界/未知键 422、CLI 缺失 503、并发已满 409、
  超时 504、CLI 失败或 STL 回读校验失败 502；
- 参数只接受有限数值并做范围校验，不接受任意 `.pipe` 文本；单次默认超时 20s、
  并发上限 2、STL 上限 5MB，均可通过环境变量配置；
- 静态预生成件仍可直接下载，容器默认无 Sculta CLI 时接口如实返回不可用提示。

## 与 Studio 预设校准写回的联动说明（T7-4）

校准结论（温度段、流量校准值、PA 值）可通过设置页「Bambu Studio 预设 →
校准结果写回」写入对应耗材预设：

- API：`POST /studio/calibrations/write`（两阶段确认，action=`studio_calibration_write`）、
  `GET /studio/calibrations`（历史记录）、
  `POST /studio/calibrations/{id}/rollback`（按记录回滚，action=`studio_calibration_rollback`）；
- 白名单字段：`nozzle_temperature`、`nozzle_temperature_initial_layer`、
  `nozzle_temperature_range_low`、`nozzle_temperature_range_high`、
  `filament_flow_ratio`、`pressure_advance`；越界 / 非数字 / 未知字段一律 422；
- 写前强制备份到 `data/studio_backups/`，写后登记应用侧 mtime 基线；记录
  前后值、备份文件名与备注，回滚前自动快照；同预设并发写入 409；
- 兼容 Studio 2.x 的字符串数组参数形态（保留多元素数组长度）；Studio 中
  重新加载预设后才会生效，真实重载仍标 🧪。
