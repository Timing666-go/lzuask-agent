import { useEffect, useRef, useState, type FormEvent } from "react";
import { ApiError } from "../api/client";
import type { ApiClient, ConversationTurn, TeamPlan, TeamProgress } from "../api/types";
import { TeamProgressPanel } from "./TeamProgressPanel";
import { WorkflowHistory, WorkflowTurns } from "./workflow/WorkflowHistory";
import { WorkflowDropOverlay, WorkflowMaterials } from "./workflow/WorkflowMaterials";
import { useWorkflowSession } from "./workflow/useWorkflowSession";
import "./team.css";

interface TeamViewProps {
  api: ApiClient;
  colleges: string[];
  onUnauthorized: () => void;
}

export function TeamView({ api, colleges, onUnauthorized }: TeamViewProps) {
  const [requirement, setRequirement] = useState("");
  const [college, setCollege] = useState("");
  const [planCount, setPlanCount] = useState(3);
  const [existingCapabilities, setExistingCapabilities] = useState("");
  const [plan, setPlan] = useState<TeamPlan | null>(null);
  const [activePlanIndex, setActivePlanIndex] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [progress, setProgress] = useState<TeamProgress[]>([]);
  const [progressOpen, setProgressOpen] = useState(false);
  const session = useWorkflowSession(api, "team", onUnauthorized, busy);
  // 用请求实例识别进度和结果。页面卸载后取消请求，迟到的回调会被忽略。
  const activeRequest = useRef<AbortController | null>(null);
  useEffect(() => () => {
    activeRequest.current?.abort();
    activeRequest.current = null;
  }, []);

  async function submit(event: FormEvent) {
    event.preventDefault();
    const brief = requirement.trim();
    if (!brief || !api.recommendTeam || activeRequest.current || session.blocked) return;

    const operation = new AbortController();
    activeRequest.current = operation;
    setBusy(true);
    setError("");
    setPlan(null);
    setActivePlanIndex(0);
    setProgress([]);
    setProgressOpen(false);
    try {
      const input = {
        requirement: brief,
        plan_count: planCount,
        college: college || null,
        existing_capabilities: existingCapabilities.trim(),
      };
      const request = { ...input, ...await session.requestContext(input) };
      if (operation.signal.aborted) return;
      const result = api.recommendTeamStream
        ? await api.recommendTeamStream(request, {
            signal: operation.signal,
            onProgress: (event) => {
              if (activeRequest.current === operation) setProgress(events => [...events, event]);
            },
          })
        : await api.recommendTeam(request);
      if (activeRequest.current === operation) {
        session.recordTurn(request, result);
        setPlan(result);
        setProgressOpen(false);
      }
    } catch (failure) {
      if (activeRequest.current !== operation) return;
      if (failure instanceof ApiError && failure.status === 401) {
        onUnauthorized();
      } else {
        setError(failure instanceof Error ? failure.message : "组队失败，请重试。");
      }
    } finally {
      if (activeRequest.current === operation) {
        activeRequest.current = null;
        setBusy(false);
      }
    }
  }

  function showTurn(turn: ConversationTurn | null) {
    session.selectRetry(turn);
    const input = turn?.workflow_input;
    const teamInput = input && !("purpose" in input) ? input : null;
    const result = turn?.workflow_result;
    setRequirement(turn?.question ?? "");
    setCollege(teamInput?.college ?? "");
    setPlanCount(teamInput?.plan_count ?? 3);
    setExistingCapabilities(teamInput?.existing_capabilities ?? "");
    setPlan(result && "roles" in result ? result : null);
    setActivePlanIndex(0);
    setError(turn?.error ?? "");
    setProgress([]);
    setProgressOpen(false);
  }

  const plans = plan?.plans ?? [];
  const selected = plans[activePlanIndex] ?? plan;
  const returnedCount = plan?.plans?.length ?? (plan?.members.length ? 1 : 0);
  const byRole = new Map(selected?.members.map(member => [member.role_id, member]));
  return (
    <section className="rm-task rm-team workflow-workspace" aria-label="组团队" {...session.dropHandlers}>
      <WorkflowHistory api={api} module="team" conversationId={session.conversationId}
        disabled={busy || session.uploading || session.opening} onUnauthorized={onUnauthorized}
        onStartNew={() => { session.startNew(); showTurn(null); }}
        onOpen={async id => showTurn(await session.openConversation(id))}>
        <h2>组团队</h2>
      </WorkflowHistory>
      <div className="workflow-content">
        <WorkflowTurns turns={session.turns} onSelect={turn => { if (!busy && !session.opening) showTurn(turn); }} />
        <form className="rm-team-brief" onSubmit={submit}>
          <div className="rm-team-brief-main">
            <label htmlFor="live-team-brief">项目需求</label>
            <textarea id="live-team-brief" rows={3} value={requirement} maxLength={1000} required
              aria-describedby="live-team-count-hint" onChange={event => setRequirement(event.target.value)}
              placeholder="例如，做医学影像分割，已有成员负责标注，还缺模型训练、临床评估和部署。" />
            <p className="rm-team-hint" id="live-team-count-hint">写清项目要解决什么、已有分工和想补哪些方向，更容易查到合适的老师。可指定每套推荐 1–6 人，默认 3 人。</p>
            <details className="rm-team-existing">
              <summary>已有分工（选填）</summary>
              <textarea aria-label="已有分工" rows={2} value={existingCapabilities} maxLength={500}
                onChange={event => setExistingCapabilities(event.target.value)} placeholder="例如：已有成员负责性能测试" />
            </details>
            <WorkflowMaterials session={session} disabled={busy || session.opening} />
          </div>
          <div className="rm-team-roles">
            <label className="rm-field" htmlFor="live-team-college">
              学院范围
              <select id="live-team-college" value={college} onChange={event => setCollege(event.target.value)}>
                <option value="">全部学院</option>
                {colleges.map(item => <option key={item} value={item}>{item}</option>)}
              </select>
            </label>
            <label className="rm-field" htmlFor="live-team-plan-count">
              方案数量
              <select id="live-team-plan-count" value={planCount} onChange={event => setPlanCount(Number(event.target.value))}>
                {[1, 2, 3, 4, 5].map(n => <option key={n} value={n}>{n} 套</option>)}
              </select>
            </label>
            <button type="submit" className="rm-action" disabled={busy || session.blocked || !requirement.trim()}>
              {busy ? "正在规划与查证…" : "生成团队方案"}
            </button>
            {error ? <p className="rm-team-error" role="alert">{error}</p> : null}
          </div>
        </form>
        {progress.length > 0 ? (
          <TeamProgressPanel
            events={progress}
            busy={busy}
            failed={Boolean(error)}
            open={progressOpen}
            onToggle={() => setProgressOpen(open => !open)}
          />
        ) : busy ? <p role="status">正在提交组队需求…</p> : null}
        {plan && selected ? (
          <section className="rm-team-plan" aria-labelledby="live-team-result-title">
            <div className="rm-plan-heading">
              <h2 id="live-team-result-title">{plan.status === "clarify" ? "请确认需求" : "团队方案"}</h2>
            </div>
            {plan.status !== "clarify" ? (
              <div className="rm-team-plan-strip">
                {plans.length > 1 ? (
                  <div className="rm-team-plan-options" role="group" aria-label="切换团队方案">
                    {plans.map((_, index) => (
                      <button key={index} type="button" aria-pressed={activePlanIndex === index}
                        onClick={() => setActivePlanIndex(index)}>
                        方案 {index + 1}
                      </button>
                    ))}
                  </div>
                ) : null}
                <p aria-live="polite">
                  共 {returnedCount} 套，已匹配 {selected.members.length} / {plan.roles.length} 个岗位
                </p>
              </div>
            ) : null}
            {selected.note ? <p className="rm-plan-brief">{selected.note}</p> : null}
            {plan.roles.length ? (
              <>
                <div className="rm-team-roster-columns" aria-hidden="true">
                  <span>岗位与任务</span><span>推荐教师</span><span>推荐依据</span>
                </div>
                <ul className="rm-team-roster" aria-label="当前方案的岗位和成员">
                  {plan.roles.map(role => {
                    const member = byRole.get(role.role_id);
                    return (
                      <li className="rm-team-roster-row" key={activePlanIndex + "-" + role.role_id}>
                        <div>
                          <h3>{role.name}</h3>
                          <p className="rm-team-secondary">{role.task}</p>
                        </div>
                        <div>
                          {member ? (
                            <>
                              <h4>{member.name}{member.title ? <span>{member.title}</span> : null}</h4>
                              <p className="rm-team-secondary">{member.college}</p>
                            </>
                          ) : <span className="rm-team-vacancy">待补位</span>}
                        </div>
                        <div className="rm-team-evidence">
                          {member ? (
                            <>
                              <p>{member.reason}</p>
                              <details>
                                <summary>查看原文</summary>
                                <blockquote>{member.evidence_quote}</blockquote>
                                {/^https?:\/\//i.test(member.source_url) ? (
                                  <a href={member.source_url} target="_blank" rel="noreferrer">教师资料来源</a>
                                ) : null}
                              </details>
                            </>
                          ) : <p className="rm-team-secondary">暂无可分配的教师</p>}
                        </div>
                      </li>
                    );
                  })}
                </ul>
              </>
            ) : null}
          </section>
        ) : null}
      </div>
      {session.dragging && <WorkflowDropOverlay />}
    </section>
  );
}
