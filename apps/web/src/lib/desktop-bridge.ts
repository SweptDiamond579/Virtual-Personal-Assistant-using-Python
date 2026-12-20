"use client";

import type { DesktopAction, DeviceIdentity, SignedDeviceResult } from "@jarvis/protocol";
import { post } from "./api";
import { onServerEvent } from "./realtime";
import { useJarvis } from "./store";

/**
 * Desktop companion bridge (active only inside the Tauri app).
 * The backend proposes an action; the Rust layer enforces the local policy and
 * executes it; we relay the outcome. This file never executes anything itself.
 */

export interface DesktopInfo {
  version: string;
  os: string;
  emergency_stop: boolean;
  policy: {
    apps: { id: string; label: string }[];
    roots: { id: string; label: string; path: string; writable: boolean }[];
    max_file_bytes: number;
  };
}

export function inDesktopApp(): boolean {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
}

async function invoke<T>(cmd: string, args?: Record<string, unknown>): Promise<T> {
  const core = await import("@tauri-apps/api/core");
  return core.invoke<T>(cmd, args);
}

export const desktopInfo = () => invoke<DesktopInfo>("desktop_info");
/** Public key only; the private key never leaves the Rust process. */
export const deviceIdentity = () => invoke<DeviceIdentity>("device_identity");
export const setDesktopEmergencyStop = (enabled: boolean) => invoke<boolean>("set_emergency_stop", { enabled });

let started = false;

export function startDesktopBridge(): () => void {
  if (!inDesktopApp() || started) return () => undefined;
  started = true;
  const off = onServerEvent(async (e) => {
    if (e.type === "system.status") {
      // Mirror the server-side emergency stop into the local Rust kill switch.
      try {
        await setDesktopEmergencyStop(e.data.status.emergency_stop);
      } catch {
        /* the desktop keeps its own state if the call fails */
      }
      return;
    }
    if (e.type !== "device.action.request") return;
    const req = e.data.request;
    if (useJarvis.getState().auth.session?.client_kind !== "desktop") return;
    let signed: SignedDeviceResult;
    try {
      // Rust runs the action through the local policy and signs the outcome (success or refusal).
      signed = await invoke<SignedDeviceResult>("execute_action", {
        requestId: req.request_id,
        action: req.action as DesktopAction,
      });
    } catch {
      return; // malformed request id: nothing trustworthy to report; the server request times out
    }
    try {
      const { payload, signature, key_id } = signed;
      await post(`/api/devices/actions/${req.request_id}/result`, { payload, signature, key_id });
    } catch {
      /* request expired server-side, or the signature was rejected (re-pair this desktop) */
    }
  });
  return () => {
    off();
    started = false;
  };
}
