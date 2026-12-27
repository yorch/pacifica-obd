// One long read (or a sequence of them) as a screen sees it: progress while it
// runs, and a Cancel that works from the first moment.
//
// The server answers a read only when it is finished, so the job is found by name in
// the job list. That list, not the four-second status poll, is what Cancel uses.

import { api } from "./api.js";
import { toast } from "./components.js";

const POLL_MS = 500;
const LIVE = new Set(["running", "queued"]);
// A search asks the whole address range three times, once per question (uds.py).
const PROBES = ["1003", "22F100", "22F190"];
const SEARCH_SHARE = 0.9;

// How far through a scan the last probed address is, as 0..1, or null if unknown.
// `readsAfter`: this scan searches a whole network first and then reads what it found.
export function scanFraction(progress, { start = "700", end = "7FF", buses = ["can-c"],
                                         readsAfter = false } = {}) {
  if (progress?.index && progress?.total) return progress.index / progress.total;
  const id = parseInt(progress?.request_id, 16);
  const low = parseInt(start, 16);
  const span = parseInt(end, 16) - low + 1;
  if (!Number.isFinite(id) || !(span > 0)) return null;
  // Some known modules are outside the range; they are asked first.
  let inside = Math.min(1, Math.max(0, id - low) / span);
  const reading = readsAfter && progress.kind === "module";
  const pass = PROBES.indexOf(progress.service);
  if (!reading && pass >= 0) inside = (pass + inside) / PROBES.length;
  if (readsAfter) inside = reading ? SEARCH_SHARE + (1 - SEARCH_SHARE) * inside
    : SEARCH_SHARE * inside;
  const bus = Math.max(0, buses.indexOf(progress.bus));
  return Math.min(1, (bus + inside) / buses.length);
}

// Wait for short reads (such as the ones a screen makes when it opens) to finish. A
// stream cannot queue behind them, and the first read of a car can take seconds. Returns
// at once if a stream holds the adapter: the server's answer then says what to stop.
export async function adapterIdle(ctx, { limitMs = 30000 } = {}) {
  const end = Date.now() + limitMs;
  while (ctx.alive() && Date.now() < end) {
    const active = (await api.jobs()).jobs.filter((job) => LIVE.has(job.state));
    if (!active.length || active.some((job) => job.holds_bus)) return;
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
}

export function createTask(ctx, { onProgress = null } = {}) {
  let current = null;         // the job name of the step in flight
  let running = false;
  let cancelled = false;

  async function mine() {
    const { jobs } = await api.jobs();
    return jobs.filter((job) => job.name === current && LIVE.has(job.state));
  }

  return {
    get running() { return running; },
    get cancelled() { return cancelled; },
    begin() { running = true; cancelled = false; },
    end() { running = false; current = null; ctx.refreshStatus(); },

    // Run one step; null when the task was already cancelled or the screen was left.
    async step(name, call) {
      if (cancelled || !ctx.alive()) return null;
      current = name;
      const timer = setInterval(async () => {
        try {
          for (const job of await mine()) if (onProgress) onProgress(job.progress || {}, job);
        } catch { /* progress is best effort */ }
      }, POLL_MS);
      setTimeout(ctx.refreshStatus, 150);     // so the top bar's Stop is live at once
      try {
        const result = await call();
        if (result?.cancelled) cancelled = true;
        return result;
      } catch (error) {
        if (error.code === "cancelled") { cancelled = true; return null; }
        throw error;
      } finally {
        clearInterval(timer);
      }
    },

    async cancel() {
      if (!running || cancelled) return;
      cancelled = true;
      toast("Stopping…", "warn");
      // The request may still be on its way to becoming a job: look again briefly.
      for (let attempt = 0; attempt < 8 && running; attempt += 1) {
        try {
          const jobs = await mine();
          for (const job of jobs) await api.cancelJob(job.id);
          if (jobs.length) break;
        } catch (error) { toast(error.message, "err", 0); break; }
        await new Promise((resolve) => setTimeout(resolve, 250));
      }
      ctx.refreshStatus();
    },
  };
}
