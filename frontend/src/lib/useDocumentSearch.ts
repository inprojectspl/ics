import { useQuery } from "@tanstack/react-query";
import { api } from "../api";
import { qk } from "./queries";
import { useDebouncedValue } from "./useDebouncedValue";

// A word, or an identifier such as v1.3 or file.md, as the backend reads it.
const TERM = /[\p{L}\p{N}]+(?:[./@-][\p{L}\p{N}]+)*/gu;

const QUOTED = /"[^"]*[\p{L}\p{N}][^"]*"/u;

/**
 * Whether the backend would search for anything in `q`: a word of at least
 * two characters, a lone digit, or anything in quotes. A single letter is
 * not a search term. Mirrors `_terms` in
 * `backend/app/services/document_search.py` (ADR-0036) without its stop
 * words; both sides are tested against the same cases.
 */
export const canSearchDocuments = (q: string) =>
  QUOTED.test(q) || (q.match(TERM) ?? []).some((term) => term.length >= 2 || /^[0-9]$/.test(term));

/** A result belongs to the current input, including during the debounce. */
export function useDocumentSearch(input: string, limit: number) {
  const q = input.trim();
  const debounced = useDebouncedValue(q, 250);
  const pending = q !== debounced;
  const enabled = canSearchDocuments(q);
  const query = useQuery({
    queryKey: qk.assetSearch(q, limit),
    queryFn: ({ signal }) => api.searchAssets(q, limit, undefined, signal),
    enabled: enabled && !pending,
    retry: false,
  });
  return {
    data: enabled && !pending ? query.data : undefined,
    error: enabled && !pending ? query.error : null,
    isSearching: enabled && (pending || query.isFetching),
  };
}
