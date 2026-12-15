import { useId } from "react";
import type { TeamProgress, TeamRole } from "../api/types";

type Lookup = Extract<TeamProgress, { kind: "lookup_started" | "lookup_finished" }>;

const stageLabels: Record<TeamProgress["kind"], string> = {
  planning: "正在规划岗位",
  planned: "已规划岗位，准备检索",
  lookup_started: "正在查证教师资料",
  lookup_finished: "正在汇总本轮检索结果",
  reviewing: "正在审阅证据，判断是否需要补查",
  drafting: "正在拟定团队方案",
  validating: "正在核对教师身份与引文",
  repairing: "正在重新核对推荐依据",
};

interface TeamProgressPanelProps {
  events: TeamProgress[];
  busy: boolean;
  failed: boolean;
  open: boolean;
  onToggle: () => void;
}

function lookupKey(role: TeamRole) {
  return JSON.stringify([role.role_id, role.name, role.task, role.query]);
}

export function TeamProgressPanel({ events, busy, failed, open, onToggle }: TeamProgressPanelProps) {
  const bodyId = useId();
  let roles: TeamRole[] = [];
  let repairs = 0;
  // 同一岗位 ID 在重规划前后对应不同定义。回退时恢复原定义的查证记录。
  const lookups = new Map<string, Map<string, Lookup>>();
  for (const event of events) {
    if (event.kind === "planned") roles = event.roles;
    if (event.kind === "repairing") repairs += 1;
    if (event.kind === "lookup_started" || event.kind === "lookup_finished") {
      const role = roles.find(item => item.role_id === event.role_id);
      if (!role) continue;
      const key = lookupKey(role);
      const roleLookups = lookups.get(key) ?? new Map<string, Lookup>();
      roleLookups.set(event.call_id, event);
      lookups.set(key, roleLookups);
    }
  }
  const latest = events.at(-1);
  const activitiesByRole = roles.map(role => Array.from(lookups.get(lookupKey(role))?.values() ?? []));
  const searching = activitiesByRole.some(activities =>
    activities.some(event => event.kind === "lookup_started")
  );
  let status = "查证结束";
  if (busy && latest) status = searching ? stageLabels.lookup_started : stageLabels[latest.kind];
  if (failed) status = "组队中断";

  return (
    <section className="rm-team-progress" aria-label="组队过程">
      <button className="rm-team-progress-toggle" type="button" aria-expanded={open}
        aria-controls={bodyId} onClick={onToggle}>
        <span className="rm-team-progress-title">组队过程</span>
        <span className="rm-team-progress-status" role="status">
          <span className="rm-team-progress-dot" data-state={failed ? "failed" : busy ? "running" : "done"} aria-hidden="true" />
          {status}{!busy && !failed && roles.length > 0 ? ` · ${roles.length} 个岗位` : null}
        </span>
        <span className="rm-team-progress-chevron" aria-hidden="true" />
      </button>
      <div className="rm-team-progress-body" hidden={!open} id={bodyId}>
        {repairs > 0 ? <p className="rm-team-repair-note">推荐依据已触发 {repairs} 次复核。</p> : null}
        {roles.length > 0 ? (
          <ul className="rm-team-progress-grid">
            {roles.map((role, index) => {
              const activities = activitiesByRole[index];
              return (
                <li className="rm-team-progress-role" key={role.role_id}>
                  <h3>{role.name}</h3>
                  <p>{role.task}</p>
                  {activities.length > 0 ? (
                    <ol className="rm-team-lookups">
                      {activities.map((event, index) => {
                        const label = event.action === "profile" ? "补读候选教师资料"
                          : index === 0 ? "检索" : "补查";
                        const outcome = event.kind === "lookup_finished"
                          ? event.action === "profile"
                            ? event.with_evidence ? "找到可用原文" : "暂无可用原文"
                            : event.incomplete
                              ? "部分查证未完成" + (event.candidates ? `，已找到 ${event.candidates} 位候选` : "")
                              : `本次找到 ${event.candidates} 位候选，${event.with_evidence} 位有原文依据`
                          : busy ? "正在查证…" : "查证中断";
                        return (
                          <li key={event.call_id}>
                            <strong>{label}{event.query ? ` · ${event.query}` : ""}</strong>
                            <span>{outcome}</span>
                          </li>
                        );
                      })}
                    </ol>
                  ) : <p className="rm-team-queued">{busy ? "等待检索" : "检索尚未开始"}</p>}
                </li>
              );
            })}
          </ul>
        ) : <p className="rm-team-queued">{busy ? "正在根据项目需求拆分岗位。" : "岗位规划未完成。"}</p>}
      </div>
    </section>
  );
}
