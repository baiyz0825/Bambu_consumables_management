# 更新日志

本文档记录了3D耗材管理系统的所有重要变更。

格式基于 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.0.0/)，
并且本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [未发布]

### 新增：AMS Lite 高精度原创 Sculta 资产（T7-11）

- **高精度原创资产**：重写 `tools/sculta/scripts/ams-lite-sculta.pipe`，按官方公开规格 397×208×342 mm 以 1:1 建模，保留 `ams → frame + coil_0..coil_3` 契约；`ams-lite-sculta.glb` 由约 40 KB / 1,122 tris 升级为约 1.7 MB / 59,572 tris
- **结构与细节**：圆角胶囊机身与装饰盖板/螺丝、左右两列 × 前后两排四槽料盘座、Ø195.6 mm 双法兰（中心孔/减重孔/加强环）、轴套/端盖/夹爪、A 字支架/底脚/鞍座、2×2 送料塔/观察窗/橙色齿轮/黄色释放钮/顶拨片、四根 PTFE 导丝管与背部线缆；静态件合并为无 findings 的 `frame`，四个线材卷独立为 `coil_0..coil_3`
- **1:1 尺度与联动**：`model-manifest.js` 移除旧 0.82 基准与 A1 mini 比例缩放，A1 / A1 mini 均使用 `glbScale=1000`、`scale=1`，位置更新为 `[420, 0, -70]` / `[378, 0, -58]`；`coilGroupTransform` 改为绕料卷包围盒中心做 X/Y 径向缩放并保持 Z 轴盘宽；参数化回退 `AmsLiteModel` 同步为同一套 1:1 布局、双法兰、端盖、送料塔与颜色/余量/换料/HMS 联动
- **来源与边界**：几何仅依据官方公开规格与外观结构原创，未导入或复刻 MakerWorld/GrabCAD 受限许可 CAD；Sculta 脚本与 GLB 的许可/来源说明同步更新到 `tools/sculta/README.md` 与 `frontend/public/models/README.md`
- **验证**：Sculta `npm run check` 通过（含 21 组参数化校验），`npm run diagnose` 覆盖 13 脚本 / 33 零件、33 个水密、0 错误 / 0 警告；四视图渲染确认 397×208×342 mm 与四槽/送料布局；backend **687 passed**、collector **60 passed**、frontend Vitest **205 passed（18 文件）**、`next build` 成功（21 页面）。真机外观与真实浏览器 3D 拾取按约定保留 🧪

### 修复：数字孪生轨道渲染与 SSE 流式推送（T7-9 / T7-10）

- **A1 GLB 锚点生效**：`a1.glb` 的 `NAUO1..NAUO8` 占位节点名按同文件 mesh 名规范化为 `Bambulab_A1_*`，新增 `backend/scripts/normalize_twin_glb.py`（保留层级、矩阵与 BIN 块，可 dry-run/幂等执行）及对应单测；此前龙门、喷头、热床、屏幕锚点全部为空的问题修复
- **轨道与热床校准**：修正 GLB 根节点约 1002 倍缩放导致的位移放大，所有毫米运动先除以 `rootScale` 再写回子节点；床面锚点优先独立 `buildplate`，实测 A1 床面 `x≈-10.52 / y≈84.00 / z≈97.68`，喷头基准 `centerX≈-9.75 / tipY≈158.09`
- **真实打印件渲染**：真实 3MF 几何贴合 GLB 床板位置，裁剪高度从实际床面基准起算，并复用 `printBedY` 与热床同步前后移动；龙门/喷头随层高升降、喷头沿横梁走 X
- **首层换盘误报修复**：`layer_meta[0].is_plate_change=true` 是首盘开始标记，回退判断排除第 1 层，单盘任务不再误显示“换盘中”或把喷头移向 AMS 侧
- **SSE 不被 gzip 缓冲**：新增 `SSESafeGZipMiddleware`，`text/event-stream` 与已有 `Content-Encoding` 响应逐帧直通，普通大 JSON 继续 gzip；隔离浏览器实测写库到 SSE 推送约 150–300ms，不再依赖 15 秒轮询兜底
- **验证**：backend **687 passed**（含 GLB 规范化 9 项、SSE gzip 2 项）、collector **60 passed**、frontend Vitest **205 passed（18 文件）**、`next build` 成功；隔离 SQLite 浏览器的运行帧与 Layer 1→50 截图差分确认喷头/横梁/热床及打印件运动，WebGL 2 无上下文丢失、无页面异常；GitHub Actions run `50431722758` 四 job 全部通过。按用户要求，真机打印与其他机型外观验收保留 🧪

### 修复：A1 真机联调（空闲态）

- **摄像头协议校准**：`services/camera.py` 去掉未验证的 HTTP 文本认证模板，改为 A1/P1 私有 80 字节二进制认证包（`<IIII` `(0x40,0x3000,0,0)` + 32B 用户名 + 32B 访问码）和 16 字节帧头 + `size` 字节 JPEG 的帧解析；自签 TLS 模式启用 `DEFAULT:@SECLEVEL=1` 兼容老套件。真机 `/camera/frame` 返回有效 JPEG，连续 3 次短连接取帧和 `/camera/stream` multipart 均通过；`test_camera.py` 覆盖认证包布局、帧头/帧体校验与流式消费
- **FTPS 兼容修复**：`_ImplicitFTPS.connect` 补设 `self.af` 修复 Python 3.12 被动数据连接 `makepasv`；A1 的 `MLSD` 返回 `502` 时回退 `NLST`；NLST 的 `SIZE/MDTM` 使用带目录前缀的远端路径，并将目录不存在的 550 统一映射为 `not_found`。真机 `cache`/`timelapse` 列表与下载通过，`model` 缺失返回 404
- **实时降噪修正**：collector 去重条件新增完整归一化状态签名（灯光、温度、风扇、阶段等），不再因进度/AMS/耗材未变化而丢弃灯光等变化；真机灯光开→关（恢复初始状态）后 `latest-report` 与 SSE 均同步更新，`stale` 正常回落为 `false`
- **采样统计修复**：`collector/scripts/sample_mqtt.py` 的 `_summarize` 优先读取 `payload.print.msg`（兼容顶层 `msg`），解决真实报文被误计为 0 条全量/增量的问题；新增 3 个已脱敏 A1 空闲态 fixtures（全量、心跳增量、灯光增量）及对应回归测试
- **文档同步**：`docs/真机遥测字段.md`、`docs/数字孪生优化任务清单.md`、`docs/当前进度与已实现功能.md` 回填 A1 空闲态验证结果与仍未验证的打印/异常/其他机型边界（不记录真实 IP、序列号或访问码）
- **回归结果**：backend **676 passed**、collector **60 passed**、frontend Vitest **198 passed（17 文件）**、`next build` 成功，Sculta `check` / `diagnose` 通过；真机仅验证 A1 空闲态、可逆灯光、摄像头与 FTPS 列表/下载，不涉及打印、删除或危险控制

### 新增：生产模块（合盘全链路）

- 合盘算法库 `backend/app/plate_merger/`（20 个模块，纯标准库）：3MF 读写、换盘码三档预设渲染、全局槽位重映射、拼接注入、元数据重写、输出校验、层索引、版本指纹、自动排产
- 合盘 REST：上传 / 统计 / 合盘 / 产物管理 / 下载 / 预设渲染 / 测试文件 / 排产 / 下发；产物落库 `merged_artifacts`（耗材清单、MD5、下发状态），下发后自动关联打印任务
- 生产前端页面：`/production/merge` 合盘向导、`/production/gcodes` 产物库、`/production/parts` 校准件与诊断、`/settings/swap-codes` 换盘码管理
- 统一 3MF 解析器 `backend/app/threemf/` 与层索引 v2：解析对象树、切片头、逐层动作与换盘点，层索引带盘号/换盘/耗时估算/精确耗材用量，并支持普通已切片 3MF 登记与打印件几何接口
- 当前任务与层索引绑定、任务切换重绑、打印前风险检查（贴床/薄壁/高窄比/耗材匹配）及前端风险卡
- Bambu Studio 集成：CLI 切片入口与超时保护、项目/预设同步；真实本机 CLI 调用保留 🧪
- Sculta 资产管线：`.pipe` 导出 GLB/STL、8 个校准/实用件、`/production/parts` 下载与参数手册；构建期几何诊断覆盖 13 个脚本、33 个零件（水密/壁厚/截面/装配接触）

### 新增：数字孪生与设备详情页

- `/printers/[id]`：SSE 实时面板（温度/层数/风扇/灯/速度/HMS）、设备控制 Tab
- collector 全量/增量 MQTT 状态合并、sequence 去重与保守语义阶段映射；SSE 增加 `read_at/age_s/stale`、共享事件 watcher 与按需轮询
- 3D 孪生：A1 官方 CAD（STEP→GLB，25 部件）+ A1/A1 mini 优先 AMS Lite Sculta GLB（缺失或加载失败回退参数化 AMS）；真实打印件几何逐层生长、换盘/层动作时间轴、喷头/龙门估算运动、温度变色、HMS 按模块号红闪、3D 锚点拾取与信息卡；摄影棚渐变背景 + IBL 布光
- 多机型适配：`printer.model` 支持 A1 / A1 mini / P1P / P1S / X1 / X1C / X1E，按机型切换模型几何、床中心、待机位与 AMS 外观；新增 A1 mini 悬臂、P1S/X1C 封闭机箱 Sculta 示意 GLB，未知机型安全回退 A1
- 几何诊断（T5-4）：构建期用 Sculta 对 13 个内置 `.pipe` 资产执行 inspect / lint / features / clearance / section，生成可复现报告；`/production/parts` 展示可打印件壁厚、截面、装配接触与能力边界
- 设备控制 13 端点（`app/api/routers/controls.py`）：暂停/恢复/停止、速度、灯光、G-code 直发（白名单 + 温度上限）、轴移动/回零/挤出（打印中 409 拒绝）、AMS、校准
- 控制安全升级：不可逆/破坏性操作两阶段确认码与预检；摄像头单帧/MJPEG 代理；FTPS 机内文件列出/下载与两阶段删除（摄像头/FTPS 真机联调保留 🧪）

### 新增：切片精确用量结算（T7-1 / §15）

- 任务结束结算优先使用产物内精确切片用量：支持合盘 0-based 槽位与源 3MF 1-based 槽位换算、按材质/颜色唯一匹配 AMS 托盘；冲突或歧义时回退原 MQTT/AMS/预留策略
- 已有预留先释放再按精确克重扣减，取消任务按进度折算，重复结束事件幂等；默认预扣与 AMS 校准两条结算路径统一生效

### 修复：from-printer 登记同源幂等（T7-2）

- 从打印机登记 3MF 时按 `printer_id + printer_path` 复用稳定产物记录；远端 size/mtime 未变时直接返回既有产物，不再重复 FTPS 下载或新增行
- 远端内容变化时先下载到临时文件并校验 3MF，再原子替换本地文件；损坏文件返回 422 且保留上一版产物与文件，多打印机同路径互不冲突

### 新增：Sculta 参数化按需生成（T7-3）

- 新增 `backend/app/resources/sculta_parts.json`：7 类校准/实用件的固定 `.pipe` 模板与数值参数范围，作为后端校验、前端表单和真实 CLI 校验的单一事实源
- 新增 `GET /sculta/parts` 与 `POST /sculta/parts/generate`：严格校验参数名/类型/范围，不接受任意脚本；在独立临时目录调用外部 Sculta CLI，回读校验 STL 头/三角数/长度/有限坐标/落床后直接返回下载，不覆盖静态 STL
- 资源保护：默认超时 20s、并发上限 2、STL 上限 5MB（环境变量可调）；缺 CLI 返回 503，参数非法 422，并发满 409，超时 504，CLI/产物失败 502
- `/production/parts` 增加自定义参数表单与下载；新增 `npm run check:parts` 以真实 Sculta 对默认/全最小/全最大 21 组参数做几何校验
- 运行边界：本机开发自动使用 `tools/sculta/node_modules/.bin/sculta`，容器默认未内置 CLI 时保留静态下载或通过 `SCULTA_CLI` 提供外部工具；真机打印仍待验证 🧪

### 新增：Studio 校准结果写回闭环（T7-4）

- 新增 `studio_calibrations` 表（Alembic `0013_studio_calibrations`）：记录类别/预设、校准类型、写回前后值、强制备份文件、备注、回滚时间与回滚前快照
- 新增 `GET /studio/calibrations`、`POST /studio/calibrations/write`、`POST /studio/calibrations/{id}/rollback`：写回与回滚均走两阶段确认码，绑定预设/类型/数值/备注/`expected_mtime`（回滚绑定记录 ID）；执行失败不烧码，成功后才消费
- 写回仅允许 6 个白名单字段（喷嘴/首层温度、温度上下限、`filament_flow_ratio`、`pressure_advance`），严格校验有限数值/范围/整数；兼容 Studio 2.x 字符串数组与标量形态，保留数组长度与无关字段；写前强制备份、临时文件 + fsync + `os.replace` 原子替换、同预设并发锁（409）、外部改动 `expected_mtime` 乐观校验（409）、写后登记应用侧 mtime 基线
- 回滚按记录恢复写前备份，恢复前自动快照并把当前状态留作下一次可恢复备份；同时修复 `restore_preset` 无法恢复已删除预设的问题
- 设置页「Bambu Studio 预设」在耗材预设展开区提供校准表单（类型切换 / 当前值占位 / 逐字段校验 / 备注）、两阶段确认弹窗、历史记录与回滚；校准件页与 `parts-README.md` 更新为可写回 `filament_flow_ratio` 等真实字段
- 单元测试：新增后端 46 例 + 前端 13 例，覆盖校验、形态兼容、损坏 JSON、备份失败、原子写失败、并发锁、mtime 冲突、外部改动检测、确认码过期/重放/不匹配与回滚；Studio 实机重载保留 🧪

### 修复：跨进程状态持久化与缓存失效治理（T7-5）

- 新增 `backend/app/core/file_lock.py` 的 `CrossProcessLock`（线程锁 + `fcntl.flock`），支持非阻塞、超时、幂等释放与锁名清洗；切片全局锁、FTPS 按打印机锁、Studio 预设写锁全部升级为跨进程互斥（`APP_LOCK_DIR`，默认 `./data/locks`）
- 确认码已用集合从进程内 set 迁到共享 SQLite（`CONFIRM_TOKEN_DB`，默认 `./data/confirm_tokens.db`）：只存 `sha256` 指纹、保留 TTL 与容量清理，多 worker / 重启后仍能拦截重放；持久层异常 fail-closed
- Studio 应用侧 mtime 基线从纯内存改为跨进程文件锁保护的原子 JSON（`STUDIO_APP_WRITE_STATE`，默认 `./data/studio_app_writes.json`），清空内存缓存或换进程后仍能识别 Studio 外部改动，持久化失败降级进程内基线
- 层索引缓存键加入 `mtime_ns` + `size`，同名 3MF 被覆盖重算（即使大小相同或 mtime 被还原）都会重新解析，不再返回陈旧层索引
- `docker-compose*.yml` 将确认码 DB、Studio 基线与锁目录默认指向 `plate_merger_data:/data/plate-merger/state/` 共享卷，`env.example` 补充多 worker / 多实例配置说明；新增 `backend/tests/conftest.py` 隔离测试持久状态
- 单元测试：新增 `backend/tests/test_persistence_state.py` 16 例（真实子进程锁互斥、跨进程确认码重放、Studio 基线、损坏/降级路径）与缓存失效 2 例；backend 全量 **670 passed**

### 新增：AMS Lite Sculta GLB 挂载与回退（T7-6）

- A1 / A1 mini 优先挂载 `frontend/public/models/ams-lite-sculta.glb`，按精确节点名 `coil_0..coil_3` 驱动料盘颜色、余量径向缩放、换料目标槽脉冲、HMS 07/未知模块红闪与拾取高亮；AMS 信息卡补充归一化余量百分比
- Sculta GLB 以米导出、Three.js 场景以毫米计：A1 `glbScale=1000`，A1 mini `1000 × (0.7 / 0.82)`；几何已含 A1 的 0.82 基准，不重复叠加缩放（尺寸/布局已由 T7-11 升级为官方 1:1 原创资产，见上）
- 克隆场景和材质避免污染 `useGLTF` 缓存，卸载仅释放克隆材质；HEAD 探测失败、文件缺失或 glTF 加载异常时回退参数化 `AmsLiteModel`，P1 / X1 保持标准 `AmsUnitModel`
- 新增 `frontend/tests/ams-lite-glb.test.js` 11 例（GLB 契约/槽位尺寸顺序、精确节点解析、机型策略与回退、`ModelBoundary`、余量/换料/故障/缩放）并扩充 `twin-interaction.test.js`；frontend 全量 **198 passed（17 文件）**、`next build` 成功。真机浏览器 3D 拾取与实机外观保留 🧪

### 文档：任务记录、截图与最终回归（T7-7 / T7-8）

- 同步 `docs/当前进度与已实现功能.md`、`docs/功能说明.md`、`docs/架构.md`、`docs/界面.md`、任务台账、`frontend/README.md`、`frontend/public/models/README.md` 与 `tools/sculta/README.md`
- 使用隔离演示数据生成并提交 5 张界面截图（`production.png`、`production-merge.png`、`production-gcodes.png`、`production-parts.png`、`printer-detail.png`）；未接触真实数据库或打印机
- 最终门禁：backend **670 passed**、collector **54 passed**、frontend Vitest **198 passed（17 文件）**、`next build` 成功（21 页面）；Sculta `npm run check`（含 21 组参数化校验）与 `npm run diagnose`（13 脚本 / 33 零件 / 水密 33 / 0 错误 / 0 警告）均通过；`git diff --check` 无差异
- 本地任务 T0~T7 收口并 push 到 `origin/feat/digital-twin-v2`；T6-1 实机联调保持 ⏸，真机/Studio 重载/真实 3D 拾取等外部验证保留 🧪；外层 `3d-printer-cut` 仓库未修改
- CI 收口：修复 `test_sculta_parts.py` 并发用例未注入 fake CLI、在无 Sculta runner 上误报 `cli_not_found` 的问题（`cc4f278`）；GitHub Actions run `50422087444` 的 backend / collector / frontend / sculta 四 job 全部通过

### 新增：HMS 故障诊断与采集字段扩充

- collector 标准化字段 11 → 41（温度/层/风扇/灯/速度/故障/换料三要素）；`HmsError`/`HmsCleared` 事件优先于状态机
- HMS 中文码表 593 条固化到 `app/resources/hms_codes.json`（`scripts/export_hms_codes.py` 从 Studio 导出），查询接口 `/hms/meta|codes|lookup`
- 历史回补脚本 `collector/scripts/backfill_normalized.py`（enrich 模式只补缺失键）

### 新增：耗材卷、分色统计和品牌单价

- 库存和打印机托盘用耗材卷展示剩余百分比，详情可直接改剩余克数，并列出对应打印任务的消耗
- 报告按日、周、月显示柱状图，每根柱按耗材颜色分段
- 设置里按品牌填写元/千克，成本按这个单价估算
- 页面改为浅灰底、白卡片和蓝色强调，截图已更新

### 新增：同一台打印机可改走拓竹云

- 设置页登录拓竹账号。序列号相同就合并到已有打印机，不新建第二条
- 采集端能连上 8883 时仍直连；连不上时用云端令牌订同一序列号。远程开打印仍用 Handy
- 功能列表、界面截图和架构图从 README 拆到 `docs/`

### 新增：GitHub Actions 多平台镜像自动发布

- `docker-build.yml` 改为 QEMU + Buildx 多平台构建，默认 `linux/amd64,linux/arm64`，
  产出 multi-arch manifest（`docker pull` 按架构自动匹配）
- 触发：push `main` → `latest` + 短 sha；push `v*` → `v1.2.3` / `1.2.3` / `1.2`；
  PR 只构建不推送；`workflow_dispatch` 可自定义平台与是否推送
- GHA 构建缓存按服务分作用域；关闭 provenance attestation 以兼容旧版 Docker 客户端
- 镜像仓库地址切换到新账号 `ghcr.io/baiyz0825`（compose 支持 `GHCR_OWNER` 覆盖），
  同步更新 README 与部署文档中残留的旧账号/旧仓库引用

### 修复：局域网扫描扫不到打印机

- mDNS 扫描同时监听 `_bambu-discovery` 与 `_bambu-lan` 两类服务，默认扫描窗口 5s → 8s
- 新增网段扫描兜底：`POST /printers/scan-subnet` 并发 TCP 探测 8883 端口（支持网段/CIDR/单 IP，/24 约 1 秒完成）
- 新增 `GET /printers/network-info` 返回服务端网段，供前端预填
- 扫描弹窗改为「mDNS 扫描 / 网段扫描」双模式，mDNS 为空时引导切换

### 修复：移动端布局错位 + PWA 补齐

- 全局：`html/body` 横向溢出保护、惯性滚动；`body` 与外壳改用 `dvh` 高度
- 组件：Dialog 增加最大高度与内部滚动、Footer 竖排间距；Button/Input 移动端 40px+ 触控高度；下拉菜单限宽
- 页面：页头按钮组换行（首页/打印机/库存/库存详情/任务/任务详情/设置）、宽表加最小宽度横向滚动、长文本截断、报告页重构为 Card + Tailwind（原为内联样式 + 硬编码浅色，深色模式不可读）
- 深色模式：调试页黄色警告块与蓝色链接改用主题 token
- PWA：新增 `public/sw.js`（App Shell 预缓存 + 导航回落 `/offline`）、注册组件、`/offline` 兜底页；manifest 补充 `id`/`scope`/`display_override`/`shortcuts`，移除强制竖屏；重新生成 192/180/256 图标；补齐 `runtime-config.js` 默认文件避免 404

### 新增：结算优先按托盘绑定扣减（绑定真正生效）

- 新增 `_resolve_stock_id_for_tray()`：解析托盘库存时**绑定优先**，无绑定回落颜色自动匹配；返回来源标记 `binding` / `auto` / `none`
- 绑定时效按作业开始时刻判定（`bound_at <= job.started_at`），避免打印中途改绑定影响已开始作业
- 绑定目标已归档/删除时自动回落自动匹配；绑定命中即不再依赖颜色映射是否完善
- 快照新增 `tray_to_stock_source`，记录每个托盘库存来源，便于审计
- 结算与快照构建点全部改走绑定优先（PrintStarted / 冷启动补快照 / 运行中补匹配 / filament 结算 / remain 差值结算）
- 人工归因 `POST /jobs/{id}/materials/resolve` 新增 `also_bind`（默认 true）：归因同时写入托盘绑定，避免同一托盘反复归因
- 库存归档 / 合并时级联解绑指向它的托盘绑定（新增 `unbind_trays_by_stock`）
- 绑定写入逻辑下沉为 `tray_service.bind_tray_to_stock`，绑定路由与归因接口复用

### 新增：AMS 托盘绑定耗材库

- `tray_mappings` 新增 `stock_id`（外键到 `material_stocks`），`spool_id` 放宽为可空仅作 legacy 兼容
- `POST /tray-mappings` 支持绑定库存项（同托盘重复绑定自动解绑旧记录），`GET` 返回库存摘要（材质/颜色/品牌/剩余）
- `POST /tray-mappings/unbind` 解绑保持幂等
- 打印机详情页 AMS 托盘表格新增「库存绑定」列与绑定 Dialog（库存列表可搜索，含解绑入口）
- 数据库：新增迁移 `0009_tray_stock_id`；SQLite 单机模式由 `sqlite_migrate` 幂等补齐老库结构

## [0.0.3] - 2025-12-21

### 修复与增强
这是3D耗材管理系统的第三个版本，主要修复了时区处理问题，优化了库存管理性能，并增强了用户界面和调试工具集。

#### 数据库修复
- 修复消耗记录时区处理问题：确保所有消耗记录的created_at时间戳正确转换为时区感知的UTC
- 优化ConsumptionRecord模型：默认值设置为当前UTC时间，提高时间戳一致性
- 新增数据库迁移脚本：处理现有数据的时区转换，保证数据完整性

#### 库存管理优化
- 库存恢复功能：新增API端点和前端界面，支持恢复已归档的库存项，包括冲突处理机制
- 库存颜色映射查询优化：重构查询逻辑，使用子查询选择每种颜色的最新映射，提升查询性能
- 动态文本颜色调整：根据背景颜色亮度自动调整文本颜色，提升不同颜色背景下的可读性
- 库存页面布局改进：采用网格系统更好地组织库存项，提供更直观的用户体验

#### 调试工具增强
- 新增数据检查脚本：`check_recent_data.py`用于异步检查并报告最近的打印任务和消耗记录
- 耗材消耗诊断指南：`CONSUMPTION_DEBUGGING.md`提供全面的诊断指南，帮助排查重复消耗记录问题
- 多个测试脚本：验证新功能并确保事件处理和打印作业模拟期间的正确日志记录

#### 日志系统增强
- 事件处理日志：在事件处理的关键节点添加详细日志，便于问题排查
- 库存变更日志：详细记录每次库存变更的前后状态和原因
- 消耗记录创建日志：记录消耗记录创建过程的详细信息

### 已知限制
- 消耗克数并非实时计算，在PrintEnded/Failed后进行结算生成
- 当tray_now=255时（表示无有效托盘/虚拟托盘），可能无法可靠归因到具体耗材卷
- AMS的remain字段可能为-1或异常值，表示数据不可信或不可用
- 多色/换料分摊功能尚未实现，当前不支持按托盘分摊消耗
- 3MF/GCode元数据兜底策略尚未实现，当remain不可用时无备选方案

## [0.0.2] - 2025-12-21

### 新增
这是3D耗材管理系统的第二个版本，主要增强了报表功能、库存管理和颜色映射系统，提升了系统的完整性和易用性。

#### 数据模型增强
- 消耗记录支持无任务关联的手动库存消耗（job_id可为空）
- 添加消耗记录和材料账本的作废功能（voided_at, void_reason字段）
- 材料账本支持反向关联（reversal_of_id）实现可逆操作
- 增强审计追踪能力，支持数据回滚和纠错

#### 报表系统
- 新增完整的报表功能模块（/reports）
- 实现日报、月报和汇总报告API
- 支持按时间、材质、打印机等维度的消耗统计
- 成本计算使用移动加权平均算法，精确计算耗材成本
- 前端报表页面展示消耗克数和估算成本

#### 库存管理改进
- 库存页面增强UI，支持按颜色搜索和排序
- 添加颜色绑定功能，支持将库存项绑定到AMS颜色码
- 实现料盘丢弃功能和料盘计数统计
- 库存归档功能，保留历史数据但不在默认列表显示
- 库存页面显示颜色覆盖率和已消耗卷数统计

#### AMS颜色映射系统
- 实现AMS颜色码到颜色名称的映射管理
- 颜色映射一旦创建不可修改，保证数据一致性
- 支持幂等写入，避免重复创建
- 颜色映射设置页面，便于管理AMS颜色码与颜色名的对应关系

#### 调试工具集
- 新增材料调试工具页面（/settings/material-debug）
- 颜色码解析工具，查看映射和匹配的库存
- 库存查询工具，检查重复或错误的记录
- 当前颜色映射表查看功能

#### 用户界面优化
- 改进库存列表展示，增加更多统计信息
- 优化报表页面布局，提供更清晰的数据展示
- 增强颜色映射管理界面，支持实时预览

### 已知限制
- 消耗克数并非实时计算，在PrintEnded/Failed后进行结算生成
- 当tray_now=255时（表示无有效托盘/虚拟托盘），可能无法可靠归因到具体耗材卷
- AMS的remain字段可能为-1或异常值，表示数据不可信或不可用
- 多色/换料分摊功能尚未实现，当前不支持按托盘分摊消耗
- 3MF/GCode元数据兜底策略尚未实现，当remain不可用时无备选方案

## [0.0.1] - 2025-12-20

### 新增
这是3D耗材管理系统的首个发布版本，专为拓竹打印机设计，通过局域网MQTT连接实现实时监控与耗材管理。

#### 打印机管理与实时监控
- 打印机接入管理：支持添加/删除打印机，保存IP/序列号/LAN访问码
- 实时状态监控：自动获取并显示打印机在线状态、打印进度、当前任务
- MQTT数据采集：通过局域网直连打印机，订阅设备报告并实时解析
- 托盘信息展示：显示当前使用托盘及所有AMS托盘状态（颜色、材质、剩余量）

#### 事件采集与处理
- MQTT连接管理：支持用户名`bblp`，密码为LAN Access Code，TLS 8883端口连接
- 原始事件存储：保存所有原始MQTT payload用于排错
- 事件标准化：从原始事件中提取关键字段并存储为标准化格式
- AMS托盘解析兼容：支持从不同固件路径抽取托盘信息

#### 打印作业管理
- PrintJob自动生成/更新：由后端事件处理器根据MQTT事件生成
- 作业去重策略：优先使用task_id/subtask_id，回退到时间+文件名组合
- 状态智能修正：当gcode_state=FINISH/IDLE时不会错误显示为running
- 打印进度跟踪：实时显示打印进度百分比和预计剩余时间

#### 耗材卷管理与托盘绑定
- 耗材卷信息录入：记录材质、颜色、初始重量、价格、供应商等详细信息
- 托盘绑定管理：支持将耗材卷绑定到打印机特定托盘，可随时解绑
- 库存状态跟踪：自动维护耗材卷状态（使用中、用完、报废等）
- 库存调整记录：支持手动盘点调整，保持库存数据准确性

#### 消耗记录与成本统计
- 自动消耗计算：打印结束时自动记录消耗，基于AMS剩余量差值计算
- 成本自动核算：根据耗材价格自动计算单次打印成本
- 消耗记录追溯：每条消耗记录关联具体打印任务和耗材卷
- 库存剩余重算：实时更新耗材卷的剩余克重估算值

#### 用户界面
- 响应式Web界面：基于Next.js构建的现代化用户界面
- 实时数据展示：使用SSE技术实现打印机状态的实时更新
- 多页面导航：包括打印机、作业、耗材卷、设置等多个功能页面
- 直观的数据可视化：通过图表和列表展示关键业务数据

### 已知限制
- 消耗克数并非实时计算，在PrintEnded/Failed后进行结算生成
- 当tray_now=255时（表示无有效托盘/虚拟托盘），可能无法可靠归因到具体耗材卷
- AMS的remain字段可能为-1或异常值，表示数据不可信或不可用
- 多色/换料分摊功能尚未实现，当前不支持按托盘分摊消耗
- 3MF/GCode元数据兜底策略尚未实现，当remain不可用时无备选方案


