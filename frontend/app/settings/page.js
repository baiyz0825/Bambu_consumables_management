import Link from "next/link";

import StudioPresetsCard from "../../components/settings/studio-presets";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "../../components/ui/card";

const ENTRIES = [
  {
    href: "/settings/cloud",
    title: "拓竹云账号",
    description: "登录后，人离开局域网时仍能收到同一台打印机的状态。序列号相同不会再出现第二条记录。",
    action: "登录或查看已绑定的打印机"
  },
  {
    href: "/settings/color-mappings",
    title: "颜色映射",
    description: "把 AMS 颜色码（如 FFFFFF / FFFFFFFF）映射成“白色 / 灰色”，用于库存匹配与自动扣减。",
    action: "去管理颜色映射"
  },
  {
    href: "/settings/material-debug",
    title: "材料调试",
    description: "按颜色码或材质查询匹配库存，排查识别和扣减问题。",
    action: "打开调试工具"
  },
  {
    href: "/settings/prices",
    title: "品牌单价",
    description: "成本报告按品牌的元/千克估算。",
    action: "去设置品牌单价"
  }
];

export default function Page() {
  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">设置</h1>
        <p className="text-sm text-muted-foreground">拓竹云账号、品牌单价、颜色映射与材料调试。</p>
      </div>

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        {ENTRIES.map((item) => (
          <Link
            key={item.href}
            href={item.href}
            className="block rounded-lg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <Card className="h-full">
              <CardHeader>
                <div className="mb-3 flex h-10 w-10 items-center justify-center rounded-2xl bg-[#f5f5f7] text-sm font-semibold text-foreground dark:bg-[#2c2c2e]">
                  {item.title.slice(0, 1)}
                </div>
                <CardTitle>{item.title}</CardTitle>
                <CardDescription>{item.description}</CardDescription>
              </CardHeader>
              <CardContent>
                <span className="text-sm font-medium text-primary">{item.action}</span>
              </CardContent>
            </Card>
          </Link>
        ))}
      </div>

      {/* T4-6：Bambu Studio 预设同步（读取 / 备份 / 恢复），非导航卡片直接内嵌 */}
      <StudioPresetsCard />
    </div>
  );
}
