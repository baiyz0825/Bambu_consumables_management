# tools/sculta —— Sculta 数字孪生资产管线（T5-1 / T5-2 / T5-4）

用 [Sculta](https://github.com/wrong-nebula/sculta)（`sculta-3d` npm 包，Rust/WASM
CSG 建模内核）从声明式 `.pipe` 脚本生成数字孪生 GLB 资产，供
`frontend/components/printer/twin/` 加载并按锚点契约驱动。

## 目录结构

```
tools/sculta/
├── package.json          # 独立包（不动 frontend/package.json），devDependency 锁 sculta-3d@0.4.7
├── package-lock.json     # 锁定构建工具链版本（可复现构建）
├── build.mjs             # 构建器：lint → 导出 GLB/STL → 校验（GLB 锚点契约 / STL 结构自检）
├── check-parametric-parts.mjs # T7-3：用真实 CLI 校验参数化模板的默认/最小/最大值
├── diagnose.mjs          # T5-4：调用 Sculta WASM 生成几何诊断报告
├── diagnose-lib.mjs      # 诊断文本解析与规则（纯函数，frontend 测试直接验证）
├── parts-README.md       # T5-3 可打印件参数手册（建议参数/观察点/预设对照）
├── scripts/
│   ├── a1-sculta.pipe        # A1 简化整机（龙门/喷头/热床/屏幕/机身）
│   ├── a1-mini-sculta.pipe   # A1 mini 单立柱悬臂示意整机
│   ├── p1s-sculta.pipe       # P1P/P1S 封闭机箱示意整机
│   ├── x1c-sculta.pipe       # X1C 深色封闭机箱示意整机
│   ├── ams-lite-sculta.pipe  # T7-11 高精度 AMS Lite（frame + coil_0..coil_3）
│   └── parts/                # T5-3 可打印校准/实用件（.pipe → frontend/public/parts/*.stl）
└── README.md             # 本文件
```

`scripts/parts/` 为 T5-3 可打印件子管线：`sculta eval` 按输出扩展名
**原生支持二进制 STL 导出**（坐标即 mm），产物校验改为 STL 结构自检
（`sculta` 头 + uint32 三角数 + 50B/三角 + 落床检查），不要求 GLB 锚点
命名契约；参数与观察点见 `parts-README.md`，前端入口 `/production/parts`。

## 使用

```bash
cd tools/sculta
npm install        # 安装 sculta-3d@0.4.7（WASM 版 CLI，无需 Rust 工具链）
npm run build      # = node build.mjs：lint + 导出 + 校验，产物写入 frontend/public/models/
npm run check      # = build.mjs --check + 参数化模板全范围真实 CLI 校验，不写产物
npm run check:parts # 只跑 T7-3 参数化模板校验
npm run diagnose   # = node diagnose.mjs：生成 frontend/generated/sculta-diagnostics.json
```

构建任一环节失败（脚本语法错误、水密/退化面检查不通过、装配接触 lint 有
findings、GLB 节点命名不符合契约）都会以非零码退出。

## 参数化动态生成（T7-3）

- 参数定义与固定模板位于 `backend/app/resources/sculta_parts.json`（单一事实源）：
  7 类校准/实用件（温度塔、流量、PA、VFA、首层、料盘支架、喷嘴清理件），
  共 8 个静态变体；动态接口只接受已登记数值参数，不接收用户脚本。
- 后端 `GET /sculta/parts` 返回参数范围与 CLI 状态；`POST /sculta/parts/generate`
  在独立临时目录执行 `sculta eval --strict --scene --out <tmp.stl> -`，
  回读校验 STL 后直接返回字节，不覆盖 `frontend/public/parts/`。
- 本机开发自动使用 `tools/sculta/node_modules/.bin/sculta`；容器镜像默认不含
  Node/Sculta，因此动态生成默认不可用（静态 STL 不受影响），需通过
  `SCULTA_CLI` 挂载外部 CLI。超时/并发分别由 `SCULTA_PART_TIMEOUT_S`（默认 20s）
  与 `SCULTA_PART_MAX_CONCURRENCY`（默认 2）限制。
- `npm run check:parts` 会对每个件的默认/全最小/全最大参数各跑一次真实 CLI
  并校验 STL 结构、有限坐标与落床（当前 21 组）。

## 几何诊断（T5-4）

`npm run diagnose` 对 `scripts/*.pipe` 与 `scripts/parts/*.pipe` 逐一调用
Sculta JS/WASM API：

- `session.inspect()`：水密、非流形边、开放边界、退化面、包围盒；
- `session.lint()`：Layer A 工艺 lint 与装配接触图；
- `session.features(part)`：平面/孔轴/对称性/对向壁厚采样；
- `clearance(a, b)`：所有零件两两最小间距（原始结果保留）；
- `section(part, z)`：包围盒 25% / 50% / 75% 高度截面回环与面积。

报告写入 `frontend/generated/sculta-diagnostics.json`（入库），生产页
`/production/parts` 读取展示；`frontend/tests/sculta-diagnostics.test.js`
校验报告结构与规则。CI 的 `sculta` job 会重新生成并用
`git diff --exit-code` 防止报告与 `.pipe` 脚本脱节。

诊断规则与边界：

- 水密/流形/退化面异常记为 error；可打印件对向壁厚 < 0.42mm 记为 warn；
- Sculta 0.4.7 的直接 `clearance()` 对共面贴合可能返回
  `INTERSECTING(min_dist=0)`，同一场景的 lint 接触图会给出 `FlushContact`；
  报告保留原始 clearance，并以 lint 接触图消歧，避免把正常贴合误报为错误；
- `wall_thickness` 是确定性对向壁厚采样，不等同于任意局部最薄点；
- 诊断仅覆盖仓库内置 `.pipe` 资产，不执行切片、不生成打印参数、不做
  实时运动/动画，也不分析用户上传的任意 3MF。

## 产物

| 文件（frontend/public/models/） | 大小 | 内容 | 锚点 |
|---|---|---|---|
| `a1-sculta.glb` | ~16 KB | A1 简化整机：机身 + 龙门 + 喷头 + 热床 + 屏幕（~272 tris） | `bed→heatbed` / `gantry` / `toolhead` / `screen`，`body` 为机身 |
| `a1-mini-sculta.glb` | ~15 KB | A1 mini 单立柱悬臂示意整机（180³，~260 tris） | 同上 |
| `p1s-sculta.glb` | ~16 KB | P1P/P1S 封闭机箱示意整机（256³，~306 tris） | 同上 |
| `x1c-sculta.glb` | ~16 KB | X1/X1C/X1E 深色封闭机箱示意整机（256³，~306 tris） | 同上 |
| `ams-lite-sculta.glb` | ~1.7 MB | T7-11 原创高精度 AMS Lite：397×208×342 mm、四槽料盘法兰/线材卷、A 字支架、2×2 送料塔与 PTFE 导丝管（~59,572 tris） | 根节点 `ams`，子节点 `coil_0..coil_3` + `frame` |

五份 GLB 均小于 2MB，**入库提交**（twin 现有 `a1.glb` 也入库；全新 checkout 无需
本地装 Sculta 即可跑 frontend 测试与构建）。

## 接入 twin（T5-2 已接线）

`MODEL_REGISTRY` / `ANCHOR_CONTRACT` 定义在
`frontend/components/printer/twin/model-manifest.js`：

- `a1` 默认仍指向 `/models/a1.glb`（官方 CAD 转换），保留现有观感；
- `a1mini` 指向 `a1-mini-sculta.glb`，`p1` 指向 `p1s-sculta.glb`，`x1` 指向
  `x1c-sculta.glb`；各条目带独立构建体积、床中心、待机位与 AMS 外观配置；
- GLB 缺失或加载失败时由 `FallbackPrinterModel` 按同一份几何配置降级；
- 变体 GLB 为公开规格的**示意级**结构，不是官方精细 CAD，未做实机外观验收；
- A1 / A1 mini 优先挂载 `ams-lite-sculta.glb`（`modelEntry.ams.glbPath`），
  按 `coil_0..coil_3` 驱动颜色、余量径向缩放、换料目标槽与 HMS 07 故障高亮；
  HEAD 探测失败、glTF 加载异常或文件缺失时回退参数化 `AmsLiteModel`。
  T7-11 起该 GLB 按官方公开规格 397×208×342 mm 以 1:1 建模、以米导出；
  Three.js 场景以毫米计，A1 / A1 mini 均只做 `glbScale=1000`，不再使用
  旧的 0.82 基准或打印机比例缩放。A1 mini 通过 `ams.position` 右移避免
  与 335 mm 机身重叠；参数化回退 `AmsLiteModel` 使用同一套 1:1 布局。

## 建模脚本语法要点（踩坑记录）

- 注释用 `#`；`//` 是 floor 除法不是注释。
- 续行的 `|` 必须在行首，且赋值 `name =` 的同一行必须有首个表达式
  （`name = expr` 后接 `\n    | op(...)`）。
- `rot()` 参数是**角度**不是弧度。
- `add(b, at=)` 中 `at` 是 b 的**中心点**世界坐标；对**已 rot 过**的零件做
  add 会退化成两个独立 shell（lint 报 FLOATING_SHELL）——先并集后整体旋转。
- 分离的零件若仅在面上接触（CONTACT）是干净的；体积交叠（INTERSECTING）
  是 lint finding。让连接件互相嵌入体积，而不是贴面。
- 所有 prims（box/cyl/pipe）以**中心**为原点居中；`| pivot("base")` 把零件
  原点移到包围盒底部（建议每个 part 最后设置）。
- T7-11 的 4 个 coil 各自独立导出为 `coil_0..coil_3` 网格节点，均为
  `ams` 根节点的直接子节点；静态法兰/轴芯归 `frame`，仅线材卷可着色缩放。

## 简化/原创资产边界

- A1：风罩/线壳/圆角底座等曲面简化为方框+圆柱组合；屏幕保持竖直
  （真实 ~20° 后仰：对已旋转零件做布尔并会与底座干涉，见上）。
- AMS Lite（T7-11）：依据官方公开尺寸与外观结构原创建模，补齐双法兰料卷、
  轴套/端盖、A 字支架、送料塔/观察窗/齿轮/黄色释放钮与 PTFE 管；不导入
  MakerWorld/GrabCAD 等受限许可 CAD，因此是“原创高精度结构近似”，不等同
  厂商原厂 CAD，未做实机外观对照。
- A1 mini / P1S / X1C：以悬臂/封闭机箱的尺寸与锚点关系为主，省略真实曲面、
  门板、线缆与内部细节；只用于数字孪生结构与联动，不代表官方外观精度。

## 可复现性

- `package.json` 用**精确版本** `"sculta-3d": "0.4.7"`（无 `^`/`~`），
  配合提交的 `package-lock.json` 固定工具链；
- 本记录（2026-12-19）生成环境：Node v22.23.4 / macOS（arm64），CLI
  `sculta 0.4.7 (WASM)`；
- 复现命令：`cd tools/sculta && npm ci && node build.mjs`（GLB 为确定性
  几何输出，逐字节可能有差异，但结构/命名/尺寸应一致——以
  `npm run check` 全绿为准）。

## 许可评估（GPL-3.0-or-later）

- **工具链**：`sculta-3d` 是 GPL-3.0-or-later。默认仅作为构建期 CLI 使用
  （本仓库仅 `tools/sculta/node_modules` 本地安装，不进入 frontend 依赖、
  不打包进应用镜像、不被应用代码 import）。T7-3 动态生成是可选能力：仅在
  部署方显式提供 `SCULTA_CLI`（或本机 dev 已安装 node_modules）时，由后端
  以外部子进程调用；若 Docker/CI 镜像分发含 `sculta-3d` 的运行环境，则构成
  再分发，需遵守 GPL-3（保留许可与版权声明、提供对应源码）。
- **产物**：`a1-sculta.glb` / `ams-lite-sculta.glb` 的几何由**我们自己的
  `.pipe` 脚本**（本仓库原创，非 sculta 自带素材）定义，Sculta 只是编译
  工具。按通行的「GPL 程序的普通输出不自动携带 GPL（除非输出构成对程序
  本身的衍生）」理解，几何数据不因使用 GPL 工具而被传染；作为预防措施，
  本 README 保留工具来源声明，`.pipe` 脚本头注明生成方式。
  *该结论与 GPL-3 对"输出"条款的边界解释相关，正式商用前建议过一遍法务
  确认（待法务确认项：GPL 工具产出的数据文件是否被认定为衍生作品）。*
- **frontend 应用**：不需要因引入本管线而改变许可（管线不进运行时）；
  GLB 资产若需对外声明来源，注明
  "geometry authored in-repo via sculta-3d 0.4.7 (GPL-3.0-or-later build tool)"。
