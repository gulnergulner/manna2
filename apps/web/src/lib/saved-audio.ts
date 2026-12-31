// Audio the listener saved in this browser (Cache Storage). Nothing here touches the NAS.
export type SavedAudio = { id: string; title: string; date?: string; size: number };
export const cacheName = "manna-audio-v1";
export const cacheKey = (id: string) => "/saved-audio/" + encodeURIComponent(id);

export function savedHeaders(item: { title: string; serviceDate: string; sizeBytes: number }) {
  return {
    "Content-Type": "audio/mpeg",
    "X-Manna-Title": encodeURIComponent(item.title),
    "X-Manna-Date": item.serviceDate,
    "X-Manna-Size": String(item.sizeBytes),
  };
}

export async function listSaved(): Promise<SavedAudio[]> {
  if (!window.caches) return [];
  const cache = await caches.open(cacheName);
  const entries = await Promise.all((await cache.keys()).map(async key => {
    const response = await cache.match(key);
    if (!response) return [];
    const id = decodeURIComponent(new URL(key.url).pathname.split("/").pop()!);
    return [{
      id,
      title: decodeURIComponent(response.headers.get("X-Manna-Title") ?? "") || id,
      date: response.headers.get("X-Manna-Date") ?? undefined,
      // Entries saved before the size header existed have to be measured.
      size: Number(response.headers.get("X-Manna-Size")) || (await response.blob()).size,
    }];
  }));
  return entries.flat();
}

export async function removeSaved(ids: string[]) {
  const cache = await caches.open(cacheName);
  await Promise.allSettled(ids.map(id => cache.delete(cacheKey(id))));
}

/** Dates are YYYY-MM-DD. An unknown date is never treated as old. */
export function isOlderThan(date: string | undefined, days: number, today: string) {
  return !!date && Date.parse(today) - Date.parse(date) >= days * 86_400_000;
}
