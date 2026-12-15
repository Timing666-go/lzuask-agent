import { useCallback, useEffect, useState } from "react";
import { probeEndpoint, type HealthProbe } from "../../api/admin";
import { useLatestRequest } from "./adminRequests";

export function useAdminProbes() {
  const [health, setHealth] = useState<HealthProbe | null>(null);
  const [readiness, setReadiness] = useState<HealthProbe | null>(null);
  const { begin } = useLatestRequest();

  const refresh = useCallback(() => {
    const signal = begin();
    setHealth(null);
    setReadiness(null);
    void probeEndpoint("/healthz", signal).then((result) => { if (!signal.aborted) setHealth(result); });
    void probeEndpoint("/readyz", signal).then((result) => { if (!signal.aborted) setReadiness(result); });
  }, [begin]);

  useEffect(refresh, [refresh]);
  return { health, readiness, refresh };
}

export function AdminProbeList({ health, readiness }: { health: HealthProbe | null; readiness: HealthProbe | null }) {
  return (
    <dl className="admin-probe-list">
      {([["后端存活", health], ["服务就绪", readiness]] as const).map(([label, probe]) => (
        <div className="admin-probe-row" key={label}>
          <dt>{label}</dt>
          <dd>
            {probe?.ok && <span className="admin-muted small">{probe.latencyMs} ms </span>}
            <span className={`admin-badge tone-${probe ? probe.ok ? "success" : "danger" : "neutral"}`}>
              {probe ? probe.ok ? "正常" : probe.status === "degraded" ? "依赖异常" : probe.status : "检测中"}
            </span>
          </dd>
        </div>
      ))}
      {Object.entries(readiness?.checks ?? {}).map(([name, status]) => (
        <div className="admin-probe-row" key={name}>
          <dt>{name}</dt>
          <dd>
            <span className={`admin-badge tone-${status === "ok" ? "success" : status.startsWith("ok") ? "warn" : "danger"}`} title={status}>
              {status === "ok" ? "正常" : status.startsWith("ok") ? "需关注" : "异常"}
            </span>
          </dd>
        </div>
      ))}
    </dl>
  );
}
