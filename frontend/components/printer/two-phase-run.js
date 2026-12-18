"use client";

/**
 * T4-3 两阶段确认的共用下发流程（T3-6c 抽出，供两处复用）：
 *
 * - `useTwoPhaseRun`：`detail-control-panel.js` 与孪生信息卡
 *   （`twin/twin-view.js`）共用的下发 hook——loading → 后端返回
 *   `require_confirm` 则暂存确认信息（不执行、不报错）→ 用户点确认
 *   才带 `confirm_token` 重放 → 成功/失败 toast。逻辑与原
 *   detail-control-panel 内联版本逐行等价，只是搬到这里。
 * - `ConfirmRequestDialog`：确认框 UI（标题/影响说明/`would_*` 明细/
 *   确认重放），两处共用同一份渲染，避免复制粘贴两份弹窗逻辑。
 *
 * 确认码语义不变：token 由后端签发、校验绑定与单次使用。
 */

import { useState } from "react";
import { toast } from "sonner";

import { describeControlError, pickConfirmRequest } from "../../lib/printer-control-api";
import { Button } from "../ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle
} from "../ui/dialog";

/**
 * @param {string} printerId 设备 id（空则所有下发直接忽略）
 * @param {() => void} [onRefresh] 下发成功后的状态刷新回调
 */
export function useTwoPhaseRun({ printerId, onRefresh } = {}) {
  const [pending, setPending] = useState(null);
  const [lastError, setLastError] = useState(null);
  // 后端返回 `require_confirm` 时暂存的确认信息（token + 中文影响说明）。
  // 点「确认执行」才带码重放；点「取消」静默丢弃，不产生任何请求。
  const [confirmRequest, setConfirmRequest] = useState(null);

  const busy = pending !== null;

  /**
   * 统一下发流程。语义与 detail-control-panel 原实现一致：
   * @param {string} key 按钮/loading 标识
   * @param {(confirmToken: string|null) => Promise<object>} fn 下发函数
   * @param {string} okMessage 成功 toast 兜底文案
   * @param {string|null} [confirmToken] 确认框「确认执行」时传入的确认码
   */
  async function run(key, fn, okMessage, confirmToken = null) {
    if (!printerId || busy) return false;
    setPending(key);
    setLastError(null);
    try {
      const res = await fn(confirmToken);
      const confirmInfo = pickConfirmRequest(res);
      if (confirmInfo) {
        // 首调命中破坏性动作：暂存确认信息，等用户决定，本次不算成功也不算失败
        setConfirmRequest({ ...confirmInfo, key, fn, okMessage });
        return false;
      }
      const detail = res && typeof res.detail === "string" && res.detail.trim() ? res.detail.trim() : null;
      const hint = res && typeof res.hint === "string" && res.hint.trim() ? res.hint.trim() : null;
      const warning = res && typeof res.warning === "string" && res.warning.trim() ? res.warning.trim() : null;
      const desc = [hint, warning].filter(Boolean).join("　") || null;
      toast.success(detail || okMessage, { description: desc });
      if (typeof onRefresh === "function") onRefresh();
      return true;
    } catch (err) {
      const info = describeControlError(err);
      setLastError(info);
      // 409 用 warning（可恢复的时序问题），其余用 error（真失败）
      if (info.kind === "conflict") toast.warning(info.message, { description: info.title });
      else toast.error(info.message, { description: info.title });
      return false;
    } finally {
      setPending(null);
    }
  }

  /** 确认框「确认执行」：带码重放原请求（token 由后端校验绑定与单次使用）。 */
  async function confirmExecute() {
    if (!confirmRequest || busy) return;
    const { token, key, fn, okMessage } = confirmRequest;
    setConfirmRequest(null);
    await run(key, fn, okMessage, token);
  }

  /** 关闭确认框 = 取消：静默丢弃确认码，不发任何请求。 */
  function cancelConfirm() {
    setConfirmRequest(null);
  }

  /** 前端本地校验失败：不发请求，直接提示（避免把可预判的错误丢给后端）。 */
  function rejectLocal(message) {
    const info = { status: 0, kind: "invalid", title: "输入有误", message };
    setLastError(info);
    toast.error(message, { description: "输入有误" });
  }

  return {
    run,
    busy,
    pending,
    lastError,
    clearLastError: () => setLastError(null),
    confirmRequest,
    confirmExecute,
    cancelConfirm,
    rejectLocal
  };
}

/** 两阶段确认框：`confirmRequest` 为 null 时不渲染任何弹窗。 */
export function ConfirmRequestDialog({ confirmRequest, busy = false, onConfirm, onCancel }) {
  return (
    <Dialog
      open={confirmRequest !== null}
      onOpenChange={(open) => {
        if (!open) onCancel?.();
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{confirmRequest?.title ?? "确认执行该操作？"}</DialogTitle>
          <DialogDescription>
            {confirmRequest?.impact ?? ""}
            {confirmRequest?.hint ? `（${confirmRequest.hint}）` : ""}
          </DialogDescription>
        </DialogHeader>
        {confirmRequest?.details?.length ? (
          <ul className="space-y-1 rounded-lg border bg-black/[0.02] p-3 text-xs dark:bg-white/[0.04]">
            {confirmRequest.details.map(([label, value]) => (
              <li key={label} className="flex justify-between gap-3">
                <span className="text-muted-foreground">{label}</span>
                <span className="break-all text-right font-medium">{value}</span>
              </li>
            ))}
          </ul>
        ) : null}
        <DialogFooter>
          <Button variant="outline" onClick={onCancel} disabled={busy}>
            取消
          </Button>
          <Button variant="destructive" onClick={onConfirm} disabled={busy}>
            {busy ? "下发中…" : "确认执行"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
