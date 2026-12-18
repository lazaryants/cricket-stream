import { http } from "./http";
import type { StreamStatus } from "../types/stream";

export interface LogPolicy {
  days: number;
  file_mib: number;
  total_mib: number;
}

export interface StreamPolicy {
  enabled: boolean;
  unlimited: boolean;
  attempts: number;
  delay_seconds: number;
  reset_seconds: number;
  verbose: boolean;
}

export interface CleanupPlan {
  selected: number;
  selected_bytes: number;
  token: string;
}

export interface Maintenance {
  version: string;
  disk: { total: number; used: number; free: number };
  database: number;
  sessions: number;
  logs: CleanupPlan & { size: number; files: number; protected: number };
  policy: LogPolicy;
  streams: {
    id: number;
    uuid: string;
    name: string;
    status: StreamStatus;
    retries: number;
    policy: StreamPolicy;
  }[];
}

export async function getMaintenance() {
  return (await http.get<Maintenance>("/maintenance")).data;
}

export const setRetention = (data: LogPolicy) => http.put("/maintenance/logs", data);
export const setRecovery = (uid: string, data: StreamPolicy) =>
  http.put("/maintenance/streams/" + uid, data);
export async function cleanLogs({ selected, selected_bytes, token }: CleanupPlan) {
  return (await http.post<CleanupPlan>("/maintenance/cleanup", {
    selected, selected_bytes, token,
  })).data;
}
