import type { ReactNode } from "react";
import { Navigate, Outlet } from "react-router-dom";
import { auth } from "@/api/client";
import { useMe } from "@/api/hooks";

/**
 * Gate for authenticated routes.
 *
 * Reading useMe here keeps the guard subscribed to the /me query: a 401 makes
 * the shared client middleware clear the token, this component re-renders and
 * the <Navigate> sends the user to the login page.
 */
export function RequireAuth({ children }: { children?: ReactNode }) {
  useMe();

  if (auth.get() === null) {
    return <Navigate to="/login" replace />;
  }

  return <>{children ?? <Outlet />}</>;
}

export default RequireAuth;
