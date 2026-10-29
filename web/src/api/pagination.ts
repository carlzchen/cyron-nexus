/** Load a complete API list without exceeding the gateway's page-size limit. */
import { translateCurrent } from "@/i18n";
export async function loadAllPages<T, P extends { items: T[]; total: number }>(
  fetchPage: (page: number, size: number) => Promise<P>,
): Promise<P> {
  const size = 100;
  const first = await fetchPage(1, size);
  const items = [...first.items];
  const total = first.total;
  if (!Number.isSafeInteger(total) || total < 0 || items.length > total) {
    throw new Error(translateCurrent("api.pagination_changed"));
  }
  // The initial total bounds the number of requests even if the server misbehaves.
  for (let page = 2; items.length < total && page <= Math.ceil(total / size); page += 1) {
    const next = await fetchPage(page, size);
    if (next.total !== total || next.items.length === 0 || items.length + next.items.length > total) {
      throw new Error(translateCurrent("api.pagination_changed"));
    }
    items.push(...next.items);
  }
  if (items.length !== total) throw new Error(translateCurrent("api.pagination_incomplete"));
  return { ...first, items };
}
