import { useCallback, useEffect, useRef } from "react";

export function useLatestRequest() {
  const current = useRef<AbortController | null>(null);
  const cancel = useCallback(() => current.current?.abort(), []);
  const begin = useCallback(() => {
    cancel();
    const request = new AbortController();
    current.current = request;
    return request.signal;
  }, [cancel]);
  useEffect(() => cancel, [cancel]);
  return { begin, cancel };
}

export function pollAfterResponse(load: () => Promise<void>) {
  let stopped = false;
  let timer = window.setTimeout(tick, 3000);
  async function tick() {
    await load();
    if (!stopped) timer = window.setTimeout(tick, 3000);
  }
  return () => {
    stopped = true;
    window.clearTimeout(timer);
  };
}
