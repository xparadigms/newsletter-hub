import type { Covers, Post, SectionKey } from "./types";

// Fixed tie-break order for same-day posts in the merged feed (dates are
// date-only, so daily newsletters collide constantly).
// `as const`, not SectionKey[]: with a widened element type, omitting a section
// compiles fine and that section silently disappears from the home page — while
// still appearing in its own index, in search and in the sitemap. The guard
// below turns that into a build failure.
const ORDER = ["startup", "business", "stocks", "fintech", "japan", "china", "mandarin", "watch", "podcasts"] as const;
const _orderCovers: Covers<typeof ORDER> = true;
void _orderCovers;

export function flattenLatest(
  posts: Record<SectionKey, Post[]>,
  limit: number
): Post[] {
  const all = ORDER.flatMap((key) => posts[key]);
  all.sort((a, b) => {
    const byDate = (b.date ?? "").localeCompare(a.date ?? "");
    if (byDate !== 0) return byDate;
    return ORDER.indexOf(a.section) - ORDER.indexOf(b.section);
  });
  return all.slice(0, limit);
}

// The front page always leads with the newest issue. It used to prefer the
// newest issue that had a Summary, which silently demoted a same-day issue
// published without one below an older issue. A missing Summary just means the
// lead renders without a deck.
export function pickLead(latest: Post[]): Post | null {
  return latest[0] ?? null;
}

// posts are sorted date-descending: "next" is the newer neighbor.
export function findAdjacent(
  posts: Post[],
  id: string
): { prev: Post | null; next: Post | null } {
  const i = posts.findIndex((p) => p.id === id);
  if (i === -1) return { prev: null, next: null };
  return { next: posts[i - 1] ?? null, prev: posts[i + 1] ?? null };
}

export function groupByMonth(posts: Post[]): { month: string; posts: Post[] }[] {
  const groups: { month: string; posts: Post[] }[] = [];
  for (const post of posts) {
    const month = post.date
      ? new Date(`${post.date}T00:00:00`).toLocaleDateString("en-US", {
          month: "long",
          year: "numeric",
        })
      : "Undated";
    const last = groups[groups.length - 1];
    if (last && last.month === month) last.posts.push(post);
    else groups.push({ month, posts: [post] });
  }
  return groups;
}

export function formatShortDate(date: string | null): string {
  if (!date) return "—";
  const d = new Date(`${date}T00:00:00`);
  if (Number.isNaN(d.getTime())) return date;
  return d.toLocaleDateString("en-US", { month: "short", day: "2-digit" });
}

function shuffle<T>(items: T[]): T[] {
  const out = [...items];
  for (let i = out.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [out[i], out[j]] = [out[j], out[i]];
  }
  return out;
}

/** Home's feed, as in the iOS app: newest day first, but within a day the
 *  sections come in a fresh random order on every visit — Startup no longer
 *  always leads — and take turns one issue at a time, so a section that
 *  published eight articles does not fill the screen. A section's own issues
 *  keep their order, so part 1 still comes before part 2. */
export function mixedFeed(posts: Record<SectionKey, Post[]>, limit: number): Post[] {
  const byDate = new Map<string, Map<SectionKey, Post[]>>();
  for (const key of ORDER) {
    for (const post of posts[key]) {
      const day = post.date ?? "";
      if (!byDate.has(day)) byDate.set(day, new Map());
      const sections = byDate.get(day)!;
      if (!sections.has(key)) sections.set(key, []);
      sections.get(key)!.push(post);
    }
  }
  const out: Post[] = [];
  for (const day of [...byDate.keys()].sort().reverse()) {
    const sections = byDate.get(day)!;
    const order = shuffle([...sections.keys()]);
    while (out.length < limit && [...sections.values()].some((l) => l.length)) {
      for (const key of order) {
        const next = sections.get(key)!.shift();
        if (next) out.push(next);
      }
    }
    if (out.length >= limit) break;
  }
  return out.slice(0, limit);
}

/** Explore: a random draw from the whole archive, every section and month. */
export function exploreDraw(posts: Record<SectionKey, Post[]>, count: number): Post[] {
  return shuffle(ORDER.flatMap((key) => posts[key])).slice(0, count);
}

export { shuffle };

/** Which article of a split issue this is: 2 for "Startup News #170 · 2/3". */
export function partOf(series: string | null): number | null {
  const m = series?.match(/(\d+)\s*\/\s*\d+\s*$/);
  return m ? Number(m[1]) : null;
}

/** Home, as in the iOS app (Store.days): newest day first, each day's issues
 *  in newsletter order (`order`) and, within a newsletter, by part — 1/3,
 *  2/3, 3/3. Stops after the day that reaches `limit` issues. */
export function postsByDay(
  posts: Record<SectionKey, Post[]>,
  order: readonly SectionKey[],
  limit: number
): { date: string; posts: Post[] }[] {
  const rank = new Map(order.map((k, i) => [k, i]));
  const byDate = new Map<string, { post: Post; i: number }[]>();
  for (const key of order) {
    (posts[key] ?? []).forEach((post, i) => {
      const day = post.date ?? "";
      if (!byDate.has(day)) byDate.set(day, []);
      byDate.get(day)!.push({ post, i });
    });
  }
  const out: { date: string; posts: Post[] }[] = [];
  let count = 0;
  for (const date of [...byDate.keys()].sort().reverse()) {
    if (count >= limit) break;
    const day = byDate.get(date)!.sort((a, b) => {
      const r = (rank.get(a.post.section) ?? 99) - (rank.get(b.post.section) ?? 99);
      if (r) return r;
      const pa = partOf(a.post.series) ?? Infinity;
      const pb = partOf(b.post.series) ?? Infinity;
      if (pa !== pb) return pa < pb ? -1 : 1;
      return a.i - b.i;
    });
    out.push({ date, posts: day.map((d) => d.post) });
    count += day.length;
  }
  return out;
}

/** "Today", "Yesterday", or "Saturday, November 21" — Home's day rows.
 *  Issue dates are Seoul calendar days, so "today" is Seoul's. */
export function dayTitle(date: string): string {
  if (!date) return "Undated";
  const seoul = (offsetDays: number) =>
    new Date(Date.now() - offsetDays * 86400000).toLocaleDateString("en-CA", { timeZone: "Asia/Seoul" });
  if (date === seoul(0)) return "Today";
  if (date === seoul(1)) return "Yesterday";
  return new Date(`${date}T00:00:00Z`).toLocaleDateString("en-US", {
    weekday: "long",
    month: "long",
    day: "numeric",
    timeZone: "UTC",
  });
}
