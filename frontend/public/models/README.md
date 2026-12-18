# 真实模型放置目录

把 A1 的 GLB 模型放成 **`a1.glb`**（与本文件同级），数字孪生会自动切换为真实模型。

```
frontend/public/models/a1.glb
```

## 模型契约（source of truth）

机型注册表、锚点（部件分类）契约与几何常量统一定义在：

```
frontend/components/printer/twin/model-manifest.js
```

- **机型注册表**：`printer.model`（如 "A1"）→ 模型条目（GLB 路径 + 参数化回退 + 几何常量）。
  匹配规则：小写去空白后包含条目 `id`；**未知机型一律回退默认机型 a1**。
- **统一状态映射**：温度色 / 层位姿 / 风扇 / 腔灯 / AMS 料卷 / HMS 模块定位
  由 `twin/state-mapping.js`（纯函数）+ `twin/use-twin-state.js`（归一化 hook）
  提供，GLB 与参数化模型共用，各自只实现"把值应用到对应部件"的薄层。

## 当前内置模型

仓库中的 `a1.glb` 来自 **Bambu A1 官方结构 CAD（STEP，25 个装配件）**，
用 `cascadio` 转换为 GLB。注意官方 CAD **不含 AMS Lite**——AMS 由
`components/printer/twin/ams-lite-model.js` 参数化几何叠加渲染（料盘颜色 /
换料 / HMS 联动与真实模型一致）。

若后续拿到比例正确的 AMS Lite 模型，用
`backend/scripts/merge_ams_model.py` 合并进 `a1.glb`
（自动处理米/毫米单位换算、节点变换保留），再把 model-manifest.js 里
a1 条目的 `needsAmsOverlay` 置为 `false`（或直接移除叠加渲染）即可切换。

## 推荐来源

| 来源 | 说明 | 获取 |
|---|---|---|
| MakerWorld 770920 | 精确 STEP（±0.2mm），当前内置模型来源 | 需 Bambu 账号 |
| GrabCAD「Bambu Lab AMS Lite」 | AMS Lite 单独 CAD（STEP/IGES） | 需 GrabCAD 账号，页面有 CloudFront 反爬 |
| GrabCAD A1 Combo + AMS Module | 26 个文件，含 AMS | 需 GrabCAD 账号 |

> Meshy / Tripo 等 AI 生成的模型**不要用**：结构会错乱，且无法拆件驱动。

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

**即使完全不命名也能用**：模型会整体静态显示，只是不联动。所以先放进去看效果，再决定要不要在 Blender 里改名。

## 几何/行程常量

定义在 `model-manifest.js` 的 `A1_GEOMETRY`，两种模型共用：

- 构建体积 256³；GLB 按「整机高度 ≈ 430mm」自动缩放，底部对齐床面，水平居中
- Bambu 床坐标原点在床角（0..256），模型以床中心为原点（`bedCenter: 128`）
- 热床 / 龙门行程由构建体积推出（±128mm）
- 空闲（无层索引）摆动：喷头 X ±82、热床 Y ±54 的正弦示意动画

## 接入新机型（T5-1 Sculta 资产管线）

1. 在 `model-manifest.js` 的 `MODEL_REGISTRY` 增加条目（`id` 参与
   `printer.model` 模糊匹配；GLB 路径指向 `public/models/<id>.glb`）；
2. 在 `twin/twin-view.js` 的 `MODEL_IMPLEMENTATIONS` 绑定该机型的
   `GlbModel / ProceduralModel / AccessoryModel` 组件实现；
3. GLB 节点命名遵循上面的锚点关键词（或为该机型扩展 `ANCHOR_CONTRACT`）；
4. 若几何常量不同，为条目提供独立 geometry 块，并让 `state-mapping.js`
   的位姿映射消费它（当前固定消费 `A1_GEOMETRY`）。

## 单位与朝向

- 加载器按「整机高度 ≈ 430mm」自动缩放，底部对齐床面，水平居中
- 不必手动调比例
- 朝向：假设 Z 轴向下为床面、Y 轴向上（Three.js 惯例）；若模型躺倒，需在 Blender 里先转正

## 许可提醒

Sketchfab 模型可能带 CC 署名要求。商用前请确认作者许可，并在界面或文档中保留署名。
