// Real-time updates via SSE. Server sends "changed" topics; hooks re-fetch over REST.
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { api, type EventItem, type Job } from "./api";

type Listener = () => void;

const versions: Record<string, number> = {};
const listeners = new Set<Listener>();
const eventListeners = new Set<(e: EventItem) => void>();
const jobListeners = new Set<(j: Job) => void>();
let connected = false;
let source: EventSource | null = null;

function bump(topic: string) {
  versions[topic] = (versions[topic] ?? 0) + 1;
  listeners.forEach((l) => l());
}

export function connectLive() {
  if (source) return;
  source = new EventSource("/api/stream", { withCredentials: true });
  source.addEventListener("hello", () => {
    connected = true;
    ["accounts", "groups", "workers", "strategy", "events"].forEach(bump);
  });
  source.addEventListener("changed", (e) => {
    const { topic } = JSON.parse((e as MessageEvent).data) as { topic: string };
    bump(topic);
    if (topic === "workers") bump("groups");
  });
  source.addEventListener("event", (e) => {
    const item = JSON.parse((e as MessageEvent).data) as EventItem;
    eventListeners.forEach((l) => l(item));
    bump("events");
  });
  source.addEventListener("job", (e) => {
    const job = JSON.parse((e as MessageEvent).data) as Job;
    jobListeners.forEach((l) => l(job));
  });
  source.onerror = () => {
    connected = false;
    listeners.forEach((l) => l());
  };
}

export function disconnectLive() {
  source?.close();
  source = null;
  connected = false;
}

function subscribe(l: Listener) {
  listeners.add(l);
  return () => listeners.delete(l);
}

export function useLiveConnected() {
  return useSyncExternalStore(subscribe, () => connected);
}

function useTopicsVersion(topics: string[]) {
  const key = topics.join(",");
  return useSyncExternalStore(subscribe, () => key.split(",").map((t) => versions[t] ?? 0).join("."));
}

export function useOnEvent(fn: (e: EventItem) => void) {
  const ref = useRef(fn);
  useEffect(() => {
    ref.current = fn;
  });
  useEffect(() => {
    const l = (e: EventItem) => ref.current(e);
    eventListeners.add(l);
    return () => {
      eventListeners.delete(l);
    };
  }, []);
}

export function useOnJob(fn: (j: Job) => void) {
  const ref = useRef(fn);
  useEffect(() => {
    ref.current = fn;
  });
  useEffect(() => {
    const l = (j: Job) => ref.current(j);
    jobListeners.add(l);
    return () => {
      jobListeners.delete(l);
    };
  }, []);
}

/** Fetch a resource, re-fetch when any topic changes (debounced) plus a slow safety poll. */
export function useResource<T>(path: string | null, topics: string[], pollMs = 30000) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const version = useTopicsVersion(topics);
  const [tick, setTick] = useState(0);
  const reload = useCallback(() => setTick((t) => t + 1), []);

  useEffect(() => {
    if (!path) return;
    let cancelled = false;
    const timer = setTimeout(() => {
      api
        .get<T>(path)
        .then((d) => {
          if (!cancelled) {
            setData(d);
            setError(null);
          }
        })
        .catch((e: Error) => !cancelled && setError(e.message));
    }, 150);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [path, version, tick]);

  useEffect(() => {
    const id = setInterval(reload, pollMs);
    return () => clearInterval(id);
  }, [reload, pollMs]);

  return { data, error, reload };
}
