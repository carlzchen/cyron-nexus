import { useQuery } from "@tanstack/react-query";
import { api, auth, unwrap, type Schemas } from "@/api/client";

export const ME_QUERY_KEY = ["me"] as const;

/**
 * Current user, org, roles and project groups.
 *
 * The query is disabled when there is no token so that the login page does not
 * fire an unauthenticated request. When the gateway answers 401 the shared API
 * middleware clears the token; subscribing here makes the auth guard re-render
 * and send the user back to /login.
 */
export function useMe() {
  return useQuery({
    queryKey: ME_QUERY_KEY,
    queryFn: async (): Promise<Schemas["Me"]> => unwrap(await api.GET("/me")),
    enabled: auth.get() !== null,
    staleTime: 60_000,
  });
}
