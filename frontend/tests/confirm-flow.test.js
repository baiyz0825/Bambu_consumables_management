import { describe, expect, it } from "vitest";

import {
  CONFIRM_ACTION_TITLES,
  collectWouldFields,
  describeWouldKey,
  pickConfirmRequest
} from "../lib/printer-control-api";

/**
 * T4-3d 两阶段确认的纯函数测试：`require_confirm` 响应解析。
 * 后端响应形态见 `backend/app/api/routers/controls.py` `_confirm_gate`。
 */

const STOP_RESPONSE = {
  require_confirm: true,
  confirm_token: "c1.1730000000.abcdef0123456789",
  action: "stop",
  impact: "将立即中断当前打印任务且不可恢复：任务中止、已打印部分报废。",
  would_command: "print.stop",
  hint: "停止后任务无法恢复；如需保留成品，请先暂停或等打印完成。"
};

describe("pickConfirmRequest", () => {
  it("解析完整的两阶段响应（token / 标题 / 影响说明 / would 字段）", () => {
    const info = pickConfirmRequest(STOP_RESPONSE);
    expect(info).not.toBeNull();
    expect(info.token).toBe(STOP_RESPONSE.confirm_token);
    expect(info.action).toBe("stop");
    expect(info.title).toBe(CONFIRM_ACTION_TITLES.stop);
    expect(info.title).toContain("停止");
    expect(info.impact).toContain("不可恢复");
    expect(info.hint).toContain("暂停");
    expect(info.details).toEqual([["将下发命令", "print.stop"]]);
  });

  it("AMS 换料响应带目标槽位细节", () => {
    const info = pickConfirmRequest({
      require_confirm: true,
      confirm_token: "c1.1.2",
      action: "ams_change",
      impact: "将把供料切换到槽位 2。",
      would_target: 2
    });
    expect(info.title).toBe(CONFIRM_ACTION_TITLES.ams_change);
    expect(info.details).toEqual([["目标槽位", "2"]]);
  });

  it("缺 token / 非两阶段响应 / 非对象输入返回 null", () => {
    expect(pickConfirmRequest({ require_confirm: true, confirm_token: "  " })).toBeNull();
    expect(pickConfirmRequest({ require_confirm: false, confirm_token: "c1.1.2" })).toBeNull();
    expect(pickConfirmRequest({ accepted: true })).toBeNull();
    expect(pickConfirmRequest(null)).toBeNull();
    expect(pickConfirmRequest(undefined)).toBeNull();
    expect(pickConfirmRequest("oops")).toBeNull();
  });

  it("impact 缺失时回退通用警示文案；hint 缺失为 null", () => {
    const info = pickConfirmRequest({
      require_confirm: true,
      confirm_token: "c1.1.2",
      action: "calibrate"
    });
    expect(info.impact).toContain("破坏性");
    expect(info.hint).toBeNull();
    expect(info.title).toBe(CONFIRM_ACTION_TITLES.calibrate);
  });

  it("未知动作键回退通用标题", () => {
    const info = pickConfirmRequest({
      require_confirm: true,
      confirm_token: "c1.1.2",
      action: "mystery"
    });
    expect(info.title).toBe("确认执行该破坏性操作？");
  });
});

describe("collectWouldFields / describeWouldKey", () => {
  it("只收 would_ 前缀字段并按稳定顺序输出", () => {
    const details = collectWouldFields({
      would_speed: 3000,
      would_axis: "X",
      would_distance: 10,
      impact: "..."
    });
    expect(details).toEqual([
      ["运动轴", "X"],
      ["距离（mm）", "10"],
      ["速度（mm/min）", "3000"]
    ]);
  });

  it("未收录键原样展示", () => {
    expect(describeWouldKey("would_unknown")).toBe("would_unknown");
    expect(describeWouldKey("would_line")).toBe("指令内容");
    expect(collectWouldFields(null)).toEqual([]);
    expect(collectWouldFields({})).toEqual([]);
  });
});
