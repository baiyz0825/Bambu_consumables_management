"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { describeControlError, pickConfirmRequest } from "../../lib/printer-control-api";
import {
  CALIBRATION_TYPES,
  STUDIO_CATEGORIES,
  backupPreset,
  calibrationTypeLabel,
  extractCalibrationValue,
  fieldsForCalibrationType,
  formatCalibrationTime,
  formatCalibrationValue,
  formatPresetMtime,
  formatPresetSize,
  getChanged,
  getPresetContent,
  getStudioStatus,
  listBackups,
  listCalibrations,
  listPresets,
  previewKeys,
  restorePreset,
  rollbackCalibration,
  summarizeCalibrationChanges,
  validateCalibrationInputs,
  writeCalibration,
  translateWouldLabels
} from "../../lib/studio-api";
import { Button } from "../ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle
} from "../ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle
} from "../ui/dialog";
import { Input } from "../ui/input";
import { NativeSelect } from "../ui/native-select";

/**
 * 设置页「Bambu Studio 预设」卡片（T4-6）：
 *
 * - 类别切换（耗材 / 打印工艺 / 打印机配置 / 打印机型号）+ 预设列表；
 * - 点预设名预览正文前 20 键；
 * - 备份（只读复制到应用数据目录 `data/studio_backups/`，保留最近 N 份）；
 * - 恢复：两阶段确认（复用 `printer-control-api` 的 `pickConfirmRequest`
 *   解析 + `two-phase-run` 的 `ConfirmRequestDialog` 弹窗，本组件只做
 *   无 printer 维度的本地编排），恢复前服务端会自动做「恢复前快照」；
 * - 冲突提示（T4-6b）：预览打开时每 10s 轮询 `GET /studio/presets/changed`，
 *   Studio 手动保存（外部修改）时 toast 提示并刷新预览。
 *
 * - 校准结果写回（T7-4）：耗材预设展开后提供白名单字段表单（温度 / 流量 /
 *   PA / 组合）、两阶段确认弹窗、写前强制备份、历史记录与回滚；只提交用户
 *   填写的字段，写回后自动刷新预览 / 备份 / 记录。
 */

const CHANGED_POLL_MS = 10000;

/** 恢复两阶段的本地编排（与 `useTwoPhaseRun` 同语义，无 printer 维度）。 */
function useStudioRestore({ onDone }) {
  const [busy, setBusy] = useState(false);
  const [confirmRequest, setConfirmRequest] = useState(null);

  async function run(category, name, backup, confirmToken = null) {
    if (busy) return false;
    setBusy(true);
    try {
      const res = await restorePreset(category, name, backup, confirmToken);
      const confirmInfo = pickConfirmRequest(res);
      if (confirmInfo) {
        setConfirmRequest({
          ...confirmInfo,
          title: "恢复预设（覆盖写入）",
          details: translateWouldLabels(confirmInfo.details),
          category,
          name,
          backup
        });
        return false;
      }
      const snapshot = res && res.snapshot ? `（恢复前快照：${res.snapshot}）` : "";
      toast.success(`预设「${name}」已恢复${snapshot}`);
      if (typeof onDone === "function") onDone();
      return true;
    } catch (err) {
      const info = describeControlError(err);
      toast.error(info.message, { description: info.title });
      return false;
    } finally {
      setBusy(false);
    }
  }

  async function confirmExecute() {
    if (!confirmRequest || busy) return;
    const { token, category, name, backup } = confirmRequest;
    setConfirmRequest(null);
    await run(category, name, backup, token);
  }

  return {
    run,
    busy,
    confirmRequest,
    cancelConfirm: () => setConfirmRequest(null)
  };
}

export default function StudioPresetsCard() {
  const [status, setStatus] = useState(null);
  const [category, setCategory] = useState("filament");
  const [presets, setPresets] = useState([]);
  const [selected, setSelected] = useState(null); // { name, data, mtime }
  const [backups, setBackups] = useState([]); // 选中预设的可用备份
  const [busyKey, setBusyKey] = useState(null);
  const [error, setError] = useState(null);
  // T7-4 校准写回表单 / 记录 / 确认状态
  const [calType, setCalType] = useState("temperature");
  const [calInputs, setCalInputs] = useState({});
  const [calNote, setCalNote] = useState("");
  const [calErrors, setCalErrors] = useState({});
  const [calibrations, setCalibrations] = useState([]);
  const [calBusy, setCalBusy] = useState(false);
  const [calConfirm, setCalConfirm] = useState(null);

  // 轮询需要的「上次看到的 mtime」与选中项，避免闭包过期
  const selectedRef = useRef(null);
  const sinceRef = useRef(null);
  selectedRef.current = selected;

  // 恢复成功的回调经 ref 转发，避免 hook 捕获过期的 category 闭包
  const onDoneRef = useRef(() => {});
  onDoneRef.current = () => refreshSelected();
  const restore = useStudioRestore({ onDone: () => onDoneRef.current() });

  const loadStatus = useCallback(async () => {
    try {
      const data = await getStudioStatus();
      setStatus(data);
      setError(data && data.available ? null : data?.message ?? "Bambu Studio 配置目录不可用");
    } catch (err) {
      const info = describeControlError(err);
      setError(info.message);
      setStatus({ available: false });
    }
  }, []);

  const loadPresets = useCallback(async (cat) => {
    try {
      const data = await listPresets(cat);
      setPresets(Array.isArray(data?.presets) ? data.presets : []);
      setError(null);
    } catch (err) {
      const info = describeControlError(err);
      setError(info.message);
      setPresets([]);
    }
  }, []);

  async function loadBackups(cat, name) {
    try {
      const data = await listBackups(cat, name);
      setBackups(Array.isArray(data?.backups) ? data.backups : []);
    } catch {
      setBackups([]); // 备份列表失败不阻断预览
    }
  }

  const loadCalibrations = useCallback(async (cat, name) => {
    if (cat !== "filament" || !name) {
      setCalibrations([]);
      return;
    }
    try {
      const data = await listCalibrations(cat, name);
      setCalibrations(Array.isArray(data?.calibrations) ? data.calibrations : []);
    } catch {
      setCalibrations([]); // 历史加载失败不阻断预览
    }
  }, []);

  const openPreset = useCallback(
    async (item) => {
      setBusyKey(`open:${item.name}`);
      try {
        const data = await getPresetContent(category, item.name);
        setSelected({ name: data.name, data: data.data, mtime: data.mtime });
        sinceRef.current = data.mtime;
        setCalInputs({});
        setCalErrors({});
        setCalNote("");
        loadBackups(category, data.name);
        loadCalibrations(category, data.name);
      } catch (err) {
        const info = describeControlError(err);
        toast.error(info.message, { description: info.title });
      } finally {
        setBusyKey(null);
      }
    },
    [category, loadCalibrations]
  );

  /** 选中预设的预览 / 备份列表刷新（恢复成功后回调复用）。 */
  function refreshSelected() {
    const current = selectedRef.current;
    if (current) {
      sinceRef.current = null; // 强制重新取基线
      openPreset({ name: current.name });
    }
  }

  async function doBackup(item) {
    setBusyKey(`backup:${item.name}`);
    try {
      const res = await backupPreset(category, item.name);
      toast.success(`已备份「${item.name}」（保留 ${res.kept} 份）`, {
        description: res.backup_file
      });
      if (selectedRef.current?.name === item.name) loadBackups(category, item.name);
    } catch (err) {
      const info = describeControlError(err);
      toast.error(info.message, { description: info.title });
    } finally {
      setBusyKey(null);
    }
  }

  async function doRestore(item) {
    if (!backups.length) {
      toast.warning("该预设还没有可用备份，请先备份");
      return;
    }
    setBusyKey(`restore:${item.name}`);
    try {
      await restore.run(category, item.name, backups[0]?.file, null);
    } finally {
      setBusyKey(null);
    }
  }

  function updateCalInput(key, value) {
    setCalInputs((previous) => ({ ...previous, [key]: value }));
    setCalErrors((previous) => {
      if (!previous[key] && !previous._form) return previous;
      const next = { ...previous };
      delete next[key];
      delete next._form;
      return next;
    });
  }

  async function submitCalibration(event) {
    event.preventDefault();
    if (!selected || category !== "filament" || calBusy) return;
    const fields = fieldsForCalibrationType(calType);
    const { values, errors } = validateCalibrationInputs(calInputs, fields);
    setCalErrors(errors);
    if (Object.keys(errors).length > 0) return;

    const payload = {
      category,
      name: selected.name,
      calibrationType: calType,
      values,
      note: calNote.trim() || undefined,
      expectedMtime: selected.mtime
    };
    setCalBusy(true);
    try {
      const res = await writeCalibration(payload);
      const info = pickConfirmRequest(res);
      if (info) {
        setCalConfirm({
          kind: "write",
          token: info.token,
          title: "写回校准结果",
          impact: info.impact,
          hint: info.hint,
          details: translateWouldLabels(info.details),
          payload
        });
      }
    } catch (err) {
      const info = describeControlError(err);
      toast.error(info.message, { description: info.title });
    } finally {
      setCalBusy(false);
    }
  }

  async function startRollback(record) {
    if (calBusy) return;
    setCalBusy(true);
    try {
      const res = await rollbackCalibration(record.id);
      const info = pickConfirmRequest(res);
      if (info) {
        setCalConfirm({
          kind: "rollback",
          calibrationId: record.id,
          presetName: record.preset_name,
          token: info.token,
          title: "回滚校准记录",
          impact: info.impact,
          hint: info.hint,
          details: translateWouldLabels(info.details)
        });
      }
    } catch (err) {
      const info = describeControlError(err);
      toast.error(info.message, { description: info.title });
    } finally {
      setCalBusy(false);
    }
  }

  async function executeCalConfirm() {
    if (!calConfirm || calBusy) return;
    const current = calConfirm;
    setCalConfirm(null);
    setCalBusy(true);
    try {
      if (current.kind === "write") {
        const res = await writeCalibration({ ...current.payload, confirmToken: current.token });
        toast.success(`校准结果已写回「${res.name || current.payload.name}」`, {
          description: res.backup_file ? `写前备份：${res.backup_file}` : undefined
        });
        setCalInputs({});
        setCalNote("");
        setCalErrors({});
      } else if (current.kind === "rollback") {
        const res = await rollbackCalibration(current.calibrationId, current.token);
        toast.success(`已回滚「${res.name || current.presetName || ""}」的校准记录`, {
          description: res.snapshot ? `回滚前快照：${res.snapshot}` : undefined
        });
      }
      refreshSelected();
    } catch (err) {
      const info = describeControlError(err);
      toast.error(info.message, { description: info.title });
    } finally {
      setCalBusy(false);
    }
  }

  useEffect(() => {
    loadStatus();
  }, [loadStatus]);

  useEffect(() => {
    loadPresets(category);
    setSelected(null);
    setBackups([]);
    setCalibrations([]);
    setCalInputs({});
    setCalErrors({});
    setCalNote("");
    setCalConfirm(null);
  }, [category, loadPresets]);

  // T4-6b 冲突轮询：仅在预览打开时进行
  useEffect(() => {
    if (!selected) return undefined;
    const timer = setInterval(async () => {
      const current = selectedRef.current;
      if (!current) return;
      try {
        const res = await getChanged(category, current.name, sinceRef.current);
        sinceRef.current = res?.current_mtime ?? sinceRef.current;
        if (res?.externally_modified) {
          toast.warning(`预设「${current.name}」在 Studio 中被修改过，预览已刷新`, {
            description: "如需保留 Studio 侧改动，请重新备份"
          });
          refreshSelected();
        }
      } catch {
        // 轮询失败静默：下次定时再试
      }
    }, CHANGED_POLL_MS);
    return () => clearInterval(timer);
  }, [category, selected]);

  const available = status?.available === true;

  return (
    <Card>
      <CardHeader>
        <CardTitle>Bambu Studio 预设</CardTitle>
        <CardDescription>
          {available
            ? `读取本机 Studio 用户预设（${status.path ?? ""}）；备份保存在 ${status.backup_dir ?? "应用数据目录"}。`
            : "读取本机 Bambu Studio 的用户预设，需要本机安装 Studio 或配置 BAMBU_STUDIO_CONFIG_DIR。"}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {!available ? (
          <p className="rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-200">
            {error ?? "Bambu Studio 配置目录不可用"}
          </p>
        ) : (
          <>
            <div className="flex flex-wrap gap-2">
              {STUDIO_CATEGORIES.map((item) => (
                <Button
                  key={item.key}
                  size="sm"
                  variant={category === item.key ? "default" : "outline"}
                  onClick={() => setCategory(item.key)}
                >
                  {item.label}
                  {status?.categories?.[item.key] != null ? `（${status.categories[item.key]}）` : ""}
                </Button>
              ))}
            </div>

            {error ? (
              <p className="rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-200">
                {error}
              </p>
            ) : null}

            {presets.length === 0 ? (
              <p className="text-sm text-muted-foreground">该类别下没有用户预设。</p>
            ) : (
              <ul className="divide-y rounded-lg border">
                {presets.map((item) => {
                  const isOpen = selected?.name === item.name;
                  return (
                    <li key={item.file} className="p-3">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <button
                          type="button"
                          className="text-left text-sm font-medium hover:underline"
                          onClick={() => (isOpen ? setSelected(null) : openPreset(item))}
                          disabled={busyKey === `open:${item.name}`}
                        >
                          {item.name}
                        </button>
                        <div className="flex items-center gap-3">
                          <span className="text-xs text-muted-foreground">
                            {formatPresetMtime(item.mtime)} · {formatPresetSize(item.size)}
                          </span>
                          <Button
                            size="sm"
                            variant="outline"
                            onClick={() => doBackup(item)}
                            disabled={busyKey?.startsWith("backup:") || busyKey?.startsWith("restore:")}
                          >
                            {busyKey === `backup:${item.name}` ? "备份中…" : "备份"}
                          </Button>
                          <Button
                            size="sm"
                            variant="destructive"
                            onClick={() => doRestore(item)}
                            disabled={
                              backups.length === 0 ||
                              busyKey?.startsWith("backup:") ||
                              busyKey?.startsWith("restore:")
                            }
                            title={backups.length === 0 ? "尚无可用备份" : `恢复到最近备份（共 ${backups.length} 份）`}
                          >
                            {busyKey === `restore:${item.name}` ? "恢复中…" : "恢复"}
                          </Button>
                        </div>
                      </div>

                      {isOpen && selected ? (
                        <div className="mt-3 space-y-2 rounded-lg border bg-black/[0.02] p-3 text-xs dark:bg-white/[0.04]">
                          <p className="text-muted-foreground">
                            正文前 20 键（mtime：{formatPresetMtime(selected.mtime)}）
                          </p>
                          <ul className="space-y-1">
                            {previewKeys(selected.data, 20).map(([key, value]) => (
                              <li key={key} className="flex justify-between gap-3">
                                <span className="shrink-0 font-medium">{key}</span>
                                <span className="break-all text-right text-muted-foreground">{value}</span>
                              </li>
                            ))}
                          </ul>
                          {backups.length > 0 ? (
                            <p className="text-muted-foreground">
                              可用备份 {backups.length} 份，最新：{backups[0].file}（「恢复」按最近一份执行）
                            </p>
                          ) : (
                            <p className="text-muted-foreground">尚无可用备份，点「备份」先做一份。</p>
                          )}
                        </div>
                      ) : null}

                      {isOpen && selected && category === "filament" ? (
                        <div className="mt-3 space-y-3 rounded-lg border bg-black/[0.02] p-3 dark:bg-white/[0.04]">
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                              校准结果写回
                            </p>
                            <NativeSelect
                              aria-label="校准类型"
                              className="h-8 w-28 text-xs"
                              value={calType}
                              onChange={(event) => {
                                setCalType(event.target.value);
                                setCalInputs({});
                                setCalErrors({});
                              }}
                              disabled={calBusy}
                            >
                              {CALIBRATION_TYPES.map((item) => (
                                <option key={item.key} value={item.key}>
                                  {item.label}
                                </option>
                              ))}
                            </NativeSelect>
                          </div>

                          <form className="space-y-2" onSubmit={submitCalibration}>
                            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                              {fieldsForCalibrationType(calType).map((field) => {
                                const current = extractCalibrationValue(selected.data, field.key);
                                const fieldError = calErrors[field.key];
                                return (
                                  <label key={field.key} className="block space-y-1 text-xs">
                                    <span className="flex items-center justify-between gap-2">
                                      <span className="font-medium">{field.label}</span>
                                      <span className="text-muted-foreground">
                                        {field.min}–{field.max}
                                        {field.unit ? ` ${field.unit}` : ""}
                                      </span>
                                    </span>
                                    <Input
                                      type="number"
                                      inputMode="decimal"
                                      step={field.step}
                                      min={field.min}
                                      max={field.max}
                                      className={fieldError ? "h-9 border border-red-400" : "h-9"}
                                      placeholder={
                                        current === null
                                          ? "留空表示不改"
                                          : `当前 ${formatCalibrationValue(current, field)}`
                                      }
                                      value={calInputs[field.key] ?? ""}
                                      onChange={(event) => updateCalInput(field.key, event.target.value)}
                                      disabled={calBusy}
                                    />
                                    {fieldError ? (
                                      <span className="block text-red-500">{fieldError}</span>
                                    ) : null}
                                  </label>
                                );
                              })}
                            </div>
                            <label className="block space-y-1 text-xs">
                              <span className="font-medium">备注（可选）</span>
                              <Input
                                className="h-9"
                                maxLength={500}
                                placeholder="如：温度塔第 4 段（215°C）最干净"
                                value={calNote}
                                onChange={(event) => setCalNote(event.target.value)}
                                disabled={calBusy}
                              />
                            </label>
                            {calErrors._form ? (
                              <p className="text-xs text-red-500">{calErrors._form}</p>
                            ) : null}
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <p className="text-[11px] text-muted-foreground">
                                只写白名单字段；提交后两阶段确认，写前强制备份。
                              </p>
                              <Button type="submit" size="sm" disabled={calBusy}>
                                {calBusy ? "处理中…" : "写入预设"}
                              </Button>
                            </div>
                          </form>

                          <div className="border-t border-black/[0.06] pt-2 dark:border-white/10">
                            <p className="mb-1 text-xs font-semibold">
                              校准记录（{calibrations.length}）
                            </p>
                            {calibrations.length === 0 ? (
                              <p className="text-xs text-muted-foreground">暂无校准写回记录。</p>
                            ) : (
                              <ul className="space-y-2">
                                {calibrations.map((record) => (
                                  <li
                                    key={record.id}
                                    className="rounded-lg border bg-background/60 p-2 text-xs"
                                  >
                                    <div className="flex flex-wrap items-center justify-between gap-2">
                                      <span className="font-medium">
                                        {calibrationTypeLabel(record.calibration_type)} ·{" "}
                                        {formatCalibrationTime(record.created_at)}
                                      </span>
                                      {record.rolled_back ? (
                                        <span className="text-muted-foreground">
                                          已回滚（{formatCalibrationTime(record.rolled_back_at)}）
                                        </span>
                                      ) : (
                                        <Button
                                          type="button"
                                          size="sm"
                                          variant="outline"
                                          className="h-7 px-2 text-xs"
                                          disabled={calBusy}
                                          onClick={() => startRollback(record)}
                                        >
                                          回滚
                                        </Button>
                                      )}
                                    </div>
                                    <ul className="mt-1 space-y-0.5 text-muted-foreground">
                                      {summarizeCalibrationChanges(record).map((change) => (
                                        <li key={change.key}>
                                          {change.label}：{change.text}
                                        </li>
                                      ))}
                                    </ul>
                                    <p
                                      className="mt-1 truncate text-[11px] text-muted-foreground"
                                      title={record.backup_file}
                                    >
                                      写前备份：{record.backup_file}
                                      {record.note ? ` · 备注：${record.note}` : ""}
                                    </p>
                                  </li>
                                ))}
                              </ul>
                            )}
                          </div>
                        </div>
                      ) : null}
                    </li>
                  );
                })}
              </ul>
            )}
          </>
        )}
      </CardContent>

      {restore.confirmRequest ? (
        <Dialog
          open
          onOpenChange={(open) => {
            if (!open) restore.cancelConfirm();
          }}
        >
          <DialogContent>
            <DialogHeader>
              <DialogTitle>{restore.confirmRequest.title}</DialogTitle>
              <DialogDescription>
                {restore.confirmRequest.impact}
                {restore.confirmRequest.hint ? `（${restore.confirmRequest.hint}）` : ""}
              </DialogDescription>
            </DialogHeader>
            {restore.confirmRequest.details?.length ? (
              <ul className="space-y-1 rounded-lg border bg-black/[0.02] p-3 text-xs dark:bg-white/[0.04]">
                {restore.confirmRequest.details.map(([label, value]) => (
                  <li key={label} className="flex justify-between gap-3">
                    <span className="text-muted-foreground">{label}</span>
                    <span className="break-all text-right font-medium">{value}</span>
                  </li>
                ))}
              </ul>
            ) : null}
            <DialogFooter>
              <Button variant="outline" onClick={restore.cancelConfirm} disabled={restore.busy}>
                取消
              </Button>
              <Button variant="destructive" onClick={restore.confirmExecute} disabled={restore.busy}>
                {restore.busy ? "恢复中…" : "确认恢复"}
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      ) : null}

      {calConfirm ? (
        <Dialog
          open
          onOpenChange={(open) => {
            if (!open && !calBusy) setCalConfirm(null);
          }}
        >
          <DialogContent>
            <DialogHeader>
              <DialogTitle>{calConfirm.title}</DialogTitle>
              <DialogDescription>
                {calConfirm.impact}
                {calConfirm.hint ? `（${calConfirm.hint}）` : ""}
              </DialogDescription>
            </DialogHeader>
            {calConfirm.details?.length ? (
              <ul className="space-y-1 rounded-lg border bg-black/[0.02] p-3 text-xs dark:bg-white/[0.04]">
                {calConfirm.details.map(([label, value]) => (
                  <li key={label} className="flex justify-between gap-3">
                    <span className="shrink-0 text-muted-foreground">{label}</span>
                    <span className="break-all text-right font-medium">{value}</span>
                  </li>
                ))}
              </ul>
            ) : null}
            <DialogFooter>
              <Button
                variant="outline"
                onClick={() => setCalConfirm(null)}
                disabled={calBusy}
              >
                取消
              </Button>
              <Button
                variant={calConfirm.kind === "rollback" ? "destructive" : "default"}
                onClick={executeCalConfirm}
                disabled={calBusy}
              >
                {calBusy ? "执行中…" : calConfirm.kind === "rollback" ? "确认回滚" : "确认写回"}
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      ) : null}
    </Card>
  );
}
