import { PARTS_CATALOG, downloadFileName } from "../../../lib/parts-catalog";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "../../../components/ui/card";
import ScultaPartGenerator from "../../../components/production/sculta-part-generator";
import { ScultaDiagnosticsCard } from "../../../components/production/sculta-diagnostics-card";
import SCULTA_DIAGNOSTICS from "../../../generated/sculta-diagnostics.json";

const CATEGORY_META = {
  calibration: {
    title: "校准件",
    description: "温度塔 / 流量 / PA / VFA / 首层——打印后按观察点调参，结论对照耗材档案手动复核。"
  },
  practical: {
    title: "实用件",
    description: "耗材与打印机的日常小工具。"
  }
};

const CATEGORY_LABEL = {
  calibration: "校准",
  practical: "实用"
};

/**
 * 生产 → 校准与实用件（数字孪生 T5-3c）。
 *
 * 流程说明：本页面只提供预生成 STL 下载（sculta 管线产物，见
 * tools/sculta/parts-README.md）。切片需经 Bambu Studio 导入；
 * 「登记并切片」入口（POST /plate-merger/artifacts + slice）只接受
 * Bambu 3MF，故 Studio 另存 3MF 后走合盘向导的登记入口。
 */
export default function PartsPage() {
  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">校准与实用件</h1>
        <p className="mt-1 text-sm text-muted-foreground">
          下载 sculta 参数化生成的校准件与实用件 STL，经 Bambu Studio 切片打印。
        </p>
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">打印流程</CardTitle>
          <CardDescription>
            下载 STL → Bambu Studio 导入并按每件建议参数设置 → 切片导出 3MF → 打印。
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-2 text-sm text-muted-foreground">
          <p>
            需要按高度变参的件（温度塔 / VFA 振纹方块）用 Studio 的
            <span className="mx-1 font-medium text-foreground">高度范围修饰</span>
            分段设置温度或速度，具体参数见每张卡片的「建议参数」。
          </p>
          <p>
            STL 不能直接登记到数字孪生（登记接口
            <code className="mx-1 rounded bg-muted px-1 py-0.5 text-xs">POST /plate-merger/artifacts</code>
            只接受 Bambu 3MF）；需要孪生联动时，在 Studio 另存 3MF 后到
            「合盘向导」的登记入口上传，之后可用已登记产物发起本机 CLI 切片
            （本机 macOS CLI 目前受上游缺陷阻断，见切片状态页）。
          </p>
          <p>
            🧪 待真机验证清单：校准件实际打印效果、Studio 导入 STL 切片兼容性、
            切片 3MF 登记回链。
          </p>
        </CardContent>
      </Card>

      <ScultaPartGenerator />

      <ScultaDiagnosticsCard report={SCULTA_DIAGNOSTICS} />

      {Object.entries(CATEGORY_META).map(([category, meta]) => (
        <section key={category} className="space-y-3">
          <div>
            <h2 className="text-lg font-semibold tracking-tight">{meta.title}</h2>
            <p className="text-sm text-muted-foreground">{meta.description}</p>
          </div>
          <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
            {PARTS_CATALOG.filter((part) => part.category === category).map((part) => (
              <Card key={part.id} className="flex h-full flex-col">
                <CardHeader>
                  <div className="flex items-center justify-between gap-2">
                    <CardTitle className="text-base">{part.name}</CardTitle>
                    <span className="rounded-full bg-[#0071e3]/10 px-2 py-0.5 text-[11px] text-[#0071e3] dark:bg-[#0a84ff]/10 dark:text-[#0a84ff]">
                      {CATEGORY_LABEL[part.category] ?? part.category}
                    </span>
                  </div>
                  <CardDescription>{part.purpose}</CardDescription>
                </CardHeader>
                <CardContent className="flex flex-1 flex-col gap-3">
                  <div>
                    <p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">变体 / 下载</p>
                    <div className="mt-1.5 flex flex-wrap gap-2">
                      {part.variants.map((variant) => {
                        const file = variant.file;
                        return (
                          <a
                            key={variant.id}
                            href={`/parts/${file}`}
                            download={downloadFileName(file)}
                            className="inline-flex items-center gap-1.5 rounded-md border border-black/10 px-2.5 py-1.5 text-xs font-medium transition-colors hover:bg-[#0071e3]/10 hover:text-[#0071e3] dark:border-white/15 dark:hover:bg-[#0a84ff]/10 dark:hover:text-[#0a84ff]"
                          >
                            <svg
                              width="12"
                              height="12"
                              viewBox="0 0 24 24"
                              fill="none"
                              stroke="currentColor"
                              strokeWidth="2"
                              strokeLinecap="round"
                              strokeLinejoin="round"
                              aria-hidden="true"
                            >
                              <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                              <path d="m7 10 5 5 5-5" />
                              <path d="M12 15V3" />
                            </svg>
                            {variant.label}
                          </a>
                        );
                      })}
                    </div>
                  </div>
                  <div>
                    <p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">建议参数</p>
                    <ul className="mt-1 space-y-0.5 text-sm text-muted-foreground">
                      {part.params.map((line) => (
                        <li key={line}>{line}</li>
                      ))}
                    </ul>
                  </div>
                  <div>
                    <p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">观察点</p>
                    <ul className="mt-1 space-y-0.5 text-sm text-muted-foreground">
                      {part.observations.map((line) => (
                        <li key={line}>{line}</li>
                      ))}
                    </ul>
                  </div>
                  {part.presetHint ? (
                    <p className="mt-auto border-t border-black/[0.06] pt-2 text-xs text-muted-foreground dark:border-white/10">
                      对照档案：{part.presetHint}（
                      <code className="rounded bg-muted px-1 py-0.5">GET /studio/presets?category=filament</code>
                      ，可在设置页「Bambu Studio 预设」写回并回滚）
                    </p>
                  ) : null}
                </CardContent>
              </Card>
            ))}
          </div>
        </section>
      ))}

      <p className="text-xs text-muted-foreground">
        上方静态变体为构建期预生成（tools/sculta/scripts/parts/*.pipe）；自定义参数生成需要服务端可用的
        Sculta CLI，容器默认只保留静态下载。参数手册全文见 tools/sculta/parts-README.md。
      </p>
    </div>
  );
}
