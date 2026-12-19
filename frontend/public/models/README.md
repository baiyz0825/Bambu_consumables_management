# 真实模型放置目录

数字孪生按 `printer.model` 在本目录选择 GLB；缺失或加载失败时回退到参数化模型。

| 文件 | 机型 | 来源 / 说明 |
|---|---|---|
| `a1.glb` | A1 | 官方结构 CAD 转换（25 个装配部件） |
| `a1-sculta.glb` | A1（备选） | `tools/sculta` 生成的示意级替换资产 |
| `a1-mini-sculta.glb` | A1 mini | 单立柱悬臂、180³ 示意级资产 |
| `p1s-sculta.glb` | P1P / P1S | 封闭机箱、256³ 示意级资产 |
| `x1c-sculta.glb` | X1 / X1C / X1E | 深色封闭机箱、256³ 示意级资产 |
| `ams-lite-sculta.glb` | AMS Lite | T7-11 原创高精度 Sculta 资产（397×208×342 mm、~1.7 MB / 59,572 tris）；A1 / A1 mini 优先挂载，缺失或加载失败回退 1:1 参数化 AMS |

## 模型契约（source of truth）

机型注册表、锚点（部件分类）契约与几何常量统一定义在：

```
frontend/components/printer/twin/model-manifest.js
```

- **机型注册表**：`printer.model`（如 "A1 mini"、"P1S"、"X1 Carbon"）→ 模型条目
  （GLB 路径 + 参数化布局 + AMS 配置 + 几何常量）。匹配先做别名精确匹配，
  再按 `a1mini → a1 → p1 → x1` 的顺序做包含匹配；**未知机型一律回退默认机型 a1**。
- **统一状态映射**：温度色 / 层位姿 / 风扇 / 腔灯 / AMS 料卷 / HMS 模块定位
  由 `twin/state-mapping.js`（纯函数）+ `twin/use-twin-state.js`（归一化 hook）
  提供，GLB 与参数化模型共用，各自只实现"把值应用到对应部件"的薄层。

## 当前内置模型

仓库中的 `a1.glb` 来自 **Bambu A1 官方结构 CAD（STEP，25 个装配件）**，
用 `cascadio` 转换为 GLB。官方 CAD **不含 AMS Lite**：A1 / A1 mini 会优先
叠加 `ams-lite-sculta.glb`（按 `coil_0..coil_3` 驱动颜色、余量、换料与 HMS 07），
该文件缺失或加载失败时回退 `ams-lite-model.js` 参数化几何；P1 / X1 保持
标准 AMS 参数化外观 `ams-unit-model.js`。

`ams-lite-sculta.glb` 由仓库原创 `tools/sculta/scripts/ams-lite-sculta.pipe`
按官方公开规格 397×208×342 mm 建模：左右两列 × 前后两排四槽（轴线沿 Z），
包含双法兰料卷、轴套/端盖、A 字支架、2×2 送料塔、观察窗/橙色齿轮/黄色释放钮
与 PTFE 导丝管。未导入 MakerWorld/GrabCAD 等外部受限 CAD；几何细节以官方公开
外观结构为依据，不等同原厂 CAD。

`a1.glb` 的 CAD 占位节点名（`NAUO1..NAUO8`）已用
`backend/scripts/normalize_twin_glb.py` 按同文件 `meshes[].name` 规范化为
`Bambulab_A1_*`，使 toolhead / gantry / bed / screen 锚点可被识别；脚本只改写
GLB JSON 节点名，保留层级、矩阵与 BIN 块。重新转换资产后可执行：

```bash
python3 backend/scripts/normalize_twin_glb.py frontend/public/models/a1.glb --dry-run
python3 backend/scripts/normalize_twin_glb.py frontend/public/models/a1.glb
```

若后续拿到比例正确的 AMS Lite 官方 CAD，可用
`backend/scripts/merge_ams_model.py` 合并进整机（自动处理米/毫米单位换算、
节点变换保留），再按 `model-manifest.js` 的 AMS 配件策略切换加载来源。

## 推荐来源

| 来源 | 说明 | 获取 |
|---|---|---|
| MakerWorld 770920 | 精确 STEP（±0.2mm），当前内置模型来源 | 需 Bambu 账号 |
| GrabCAD「Bambu Lab AMS Lite」 | AMS Lite 单独 CAD（STEP/IGES） | 需 GrabCAD 账号，页面有 CloudFront 反爬 |
| GrabCAD A1 Combo + AMS Module | 26 个文件，含 AMS | 需 GrabCAD 账号 |

> Meshy / Tripo 等 AI 生成的模型**不要用**：结构会错乱，且无法拆件驱动。
> T7-11 未下载或导入以上外部 AMS Lite CAD；当前内置资产为仓库原创高精度 Sculta 模型。

## 锚点契约（决定能否联动）

锚点是「打印机数据 ↔ 模型部件」的桥：五类锚点
`toolhead / gantry / bed / ams / screen`。GLB 侧由 `ANCHOR_CONTRACT[key].glb`
正则按**节点名**匹配（命中即整棵子树归该锚点，深度 ≤ 2，其余视为机身不动）；
参数化模型侧用同一组锚点组织部件 ref。

| 锚点 | GLB 节点名关键词（不区分大小写） | 参数化模型对应部件 | 驱动（数据联动） |
|---|---|---|---|
| `toolhead` | `toolhead` / `extruder` / `hotend` / `nozzle` / `喷头` | 横梁上的喷头组（`toolRef` + 喷嘴/风扇） | 随层高升降 + 走 X；喷嘴温度 → emissive |
| `gantry` | `gantry` / `x_axis` / `beam` / `rail` / `龙门` / `横梁` | 可动横梁（`gantryRef`） | 随层高升降 |
| `bed` | `heatbed` / `build_plate` / `热床` | 热床组（`bedRef`，含加热板 `bedMatRef`） | 前后移动（Y）；热床温度 → emissive |
| `ams` | `ams` / `spool` / `filament` / `料盘` | AMS lite 料卷（`coilRefs`） | 料卷颜色 / 换料目标槽高亮 / HMS 07 脉冲 |
| `screen` | `screen` / `display` / `touch` / `屏幕` | 右前角屏幕 | 静态（暂无联动） |

其余部件视为机身，保持不动。

AMS Lite Sculta GLB 额外使用精确节点名 `coil_0..coil_3` 映射四个槽位；
余量通过料卷绕包围盒中心的 X/Y 径向缩放表示（100%→1，0%→0.5），保持 Z 轴
盘宽 42 mm 不变，不依赖通用正则。该 GLB 以米导出（整体尺寸
0.397×0.342×0.208 m，Y-up），Three.js 场景以毫米计：A1 / A1 mini 均使用
`glbScale=1000`，不再叠加 0.82 或打印机比例缩放；A1 位置 `[420, 0, -70]`、
A1 mini 位置 `[378, 0, -58]`，避免与机身重叠。

**即使完全不命名也能用**：模型会整体静态显示，只是不联动。所以先放进去看效果，再决定要不要在 Blender 里改名。

## 几何/行程常量

定义在 `model-manifest.js`：`A1_GEOMETRY`、`A1_MINI_GEOMETRY`、`P1_GEOMETRY`、
`X1_GEOMETRY`，GLB 与参数化模型共用同一份条目几何：

- A1：构建体积 256³，整机高 430mm，床中心 128
- A1 mini：构建体积 180³，整机高 365mm，床中心 90
- P1 / X1：构建体积 256³，整机高 457mm，床中心 128
- GLB 按条目 `printerHeightMM` 自动缩放，底部对齐床面、水平居中
- 热床 / 龙门行程与无层索引时的估算高度均从对应条目几何读取；固件不回传
  喷头坐标，层内位置始终标注为估算

## 接入新机型（T5-1 Sculta 资产管线）

1. 在 `model-manifest.js` 的 `MODEL_REGISTRY` 增加条目（`id` / `aliases` 参与
   匹配，并提供独立 `geometry`、`glbPath`、`layout`、`ams` 配置）；
2. 在 `tools/sculta/scripts/` 增加 `.pipe` 并在 `build.mjs` 的 `REQUIRED_ANCHORS`
   登记，运行 `node build.mjs` 生成 GLB；
3. GLB 节点命名遵循上面的锚点关键词；
4. `TwinView` 会自动使用通用 GLB 加载器与 `FallbackPrinterModel`；如需专属
   组件，再在 `twin-view.js` 的 `MODEL_IMPLEMENTATIONS` 覆盖绑定。

## 单位与朝向

- 加载器按条目 `printerHeightMM` 自动缩放，底部对齐床面，水平居中
- GLB 根节点缩放后（A1 约 1002 倍），修改子节点位移前必须把场景毫米值除以
  `rootScale` 换算为本地单位；该换算集中在 `twin/glb-layout.js`
- A1 床面锚点优先使用独立 `buildplate` 节点（而非整组热床/拖板包围盒），真实
  打印件按其床面位置与裁剪基准放置，并复用 `printBedY` 随热床同步移动
- 不必手动调比例
- 朝向：假设 Z 轴向下为床面、Y 轴向上（Three.js 惯例）；若模型躺倒，需在 Blender 里先转正

## 许可提醒

Sketchfab 模型可能带 CC 署名要求。商用前请确认作者许可，并在界面或文档中保留署名。
